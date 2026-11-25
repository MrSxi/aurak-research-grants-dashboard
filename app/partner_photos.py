"""Check partner staff photos and find missing ones on each person's own official profile page.

- A dataset photo link is kept only if it loads as an image and is not a shared placeholder (the same image
  served for three or more people, e.g. a silhouette). Links that cannot be checked (timeouts, 403) are kept:
  the page shows initials if the browser cannot load them either.
- A missing photo is taken only from the person's own profile page, and only an image whose alt text, title
  or file name carries the person's surname, so a photo is never attached to the wrong person.
- robots.txt is respected for every page and image, with a few requests at a time per site.
Results are cached in data/partner_photos.json, so re-importing the datasets re-applies them without refetching.
"""
import asyncio
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config
from app.models import PartnerFaculty
from app.util import norm_text

log = logging.getLogger("partner_photos")
CACHE = config.DATA_DIR / "partner_photos.json"
TITLES = {"dr", "prof", "professor", "ts", "mr", "mrs", "ms", "miss", "assoc", "assistant", "associate", "ir", "eng",
          "engr", "sir", "dame", "phd", "bin", "binti", "bt", "b", "de", "da", "del", "van", "von", "la", "le", "al"}
LOGO = re.compile(r"logo|icon|banner|sprite|favicon|placeholder|default|avatar|silhouette|header|footer|social|"
                  r"twitter|facebook|linkedin|instagram|youtube|flag|badge|seal|crest", re.I)
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF", b"<svg", b"<?xml")


def _load_cache() -> dict:
    try:
        cache = json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    for k in ("images", "pages", "found_pages", "scholar"):
        cache.setdefault(k, {})
    return cache


def surnames(full_name: str) -> list[str]:
    toks = [t for t in norm_text(full_name).split() if t not in TITLES and len(t) >= 3]
    if not toks:
        return []
    out = [toks[-1]]
    if len(toks) >= 2 and len(toks[-2]) >= 4:
        out.append(toks[-2])  # double surnames and "Firstname bin Lastname" orders
    return out


class _Imgs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []  # (src, text) text = alt/title/aria
        self.og = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and (a.get("property") or a.get("name")) in ("og:image", "twitter:image") and a.get("content"):
            self.og = self.og or a["content"]
        if tag in ("img", "source"):
            src = a.get("src") or a.get("data-src") or a.get("data-lazy-src") or (a.get("srcset") or "").split(" ")[0]
            if src:
                self.found.append((src, " ".join(a.get(k) or "" for k in ("alt", "title", "aria-label"))))


def candidates(html: str, page_url: str, name: str) -> list[str]:
    p = _Imgs()
    try:
        p.feed(html)
    except Exception:  # broken markup: use what was parsed
        pass
    keys = surnames(name)
    out = []
    pairs = p.found + ([(p.og, "")] if p.og else [])
    for src, text in pairs:
        if src.startswith("data:"):
            continue
        url = urljoin(page_url, src.strip())
        fname = norm_text(urlparse(url).path.rsplit("/", 1)[-1])
        if LOGO.search(urlparse(url).path):
            continue
        hay = norm_text(text) + " " + fname
        if keys and any(re.search(rf"\b{re.escape(k)}\b", hay) or k in fname.replace(" ", "") for k in keys):
            if url not in out:
                out.append(url)
    return out[:3]


class Fetcher:
    def __init__(self, client: httpx.AsyncClient, per_host: int = 2, delay: float = 0.4):
        self.client, self.per_host, self.delay = client, per_host, delay
        self.sems = defaultdict(lambda: asyncio.Semaphore(self.per_host))
        self.robots: dict[str, RobotFileParser | None] = {}
        self.down = Counter()  # consecutive connection failures per site; a site that keeps failing is skipped
        self.robot_locks = defaultdict(asyncio.Lock)

    async def allowed(self, url: str) -> bool:
        u = urlparse(url)
        base = f"{u.scheme}://{u.netloc}"
        async with self.robot_locks[base]:
            if base not in self.robots:
                rp = RobotFileParser()
                try:
                    r = await self.client.get(base + "/robots.txt", timeout=15)
                    rp.parse(r.text.splitlines() if r.status_code == 200 else [])
                except httpx.HTTPError:
                    rp.parse([])
                    self.down[u.netloc] += 5  # the site does not answer at all: skip its pages
                self.robots[base] = rp
        return self.robots[base].can_fetch(config.HTTP_USER_AGENT, url)

    async def get(self, url: str, max_bytes: int = 3_000_000):
        u = urlparse(url or "")
        if u.scheme not in ("http", "https") or not u.netloc:
            return "error:bad-url", None, b""
        if self.down[u.netloc] >= 5:
            return "error:site-down", None, b""
        try:
            if not await self.allowed(url):
                return "robots", None, b""
        except (ValueError, httpx.HTTPError):
            return "error:robots", None, b""
        async with self.sems[urlparse(url).netloc]:
            if self.down[u.netloc] >= 5:  # checked again: it may have failed while this request waited
                return "error:site-down", None, b""
            try:
                async with self.client.stream("GET", url, timeout=25) as r:
                    body = b""
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > max_bytes:
                            break
                    await asyncio.sleep(self.delay)
                    self.down[u.netloc] = 0
                    return r.status_code, r.headers.get("content-type", ""), body
            except (httpx.HTTPError, OSError, ValueError) as e:
                if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout)):
                    self.down[u.netloc] += 1
                await asyncio.sleep(self.delay)
                return f"error:{type(e).__name__}", None, b""


def _image_result(status, ctype, body) -> dict:
    if status == "robots":
        return {"status": "unverified", "why": "robots"}
    if not isinstance(status, int) or status in (401, 403, 429) or status >= 500:
        return {"status": "unverified", "why": str(status)}
    if status != 200:
        return {"status": "bad", "why": str(status)}
    is_img = (ctype or "").startswith("image/") or body[:8].startswith(IMAGE_MAGIC)
    if not is_img or len(body) < 600:
        return {"status": "bad", "why": "not an image" if not is_img else "tiny"}
    return {"status": "ok", "sha": hashlib.sha1(body).hexdigest(), "bytes": len(body)}


async def _run(people: list[tuple], cache: dict, find_missing: bool):
    today = date.today().isoformat()
    headers = {"User-Agent": config.HTTP_USER_AGENT, "Accept": "*/*"}
    async with httpx.AsyncClient(headers=headers, follow_redirects=True, http2=False) as client:
        f = Fetcher(client)

        async def check_image(url):
            if url in cache["images"]:
                return cache["images"][url]
            res = _image_result(*(await f.get(url)))
            res["checked"] = today
            cache["images"][url] = res
            return res

        async def one(pid, name, image_url, profile_url):
            if image_url:
                await check_image(image_url)
                return
            if not find_missing or not profile_url or profile_url in cache["found_pages"] or profile_url in cache["pages"]:
                return
            status, ctype, body = await f.get(profile_url, max_bytes=1_500_000)
            cache["pages"][profile_url] = {"status": status if isinstance(status, int) else str(status), "checked": today}
            if status != 200 or "html" not in (ctype or ""):
                return
            for url in candidates(body.decode("utf-8", "ignore"), profile_url, name):
                res = await check_image(url)
                if res["status"] in ("ok", "unverified") and res.get("why") != "robots":
                    cache["found_pages"][profile_url] = url
                    return

        tasks = [one(*p) for p in people]
        done = 0
        for chunk in range(0, len(tasks), 200):
            await asyncio.gather(*tasks[chunk:chunk + 200])
            done += len(tasks[chunk:chunk + 200])
            log.info("Photos: %d / %d people checked", done, len(tasks))
            CACHE.write_text(json.dumps(cache), encoding="utf-8")


def check_photos(db: Session, find_missing: bool = True) -> dict:
    """Check every dataset photo, look for missing ones, then apply the results."""
    cache = _load_cache()
    people = [(p.id, p.full_name, p.image_url, p.profile_url) for p in db.scalars(select(PartnerFaculty))]
    asyncio.run(_run(people, cache, find_missing))
    CACHE.write_text(json.dumps(cache), encoding="utf-8")
    return apply_photos(db)


SCHOLAR_DELAY = 15  # seconds between Google Scholar profile pages (it blocks fast automated reading)


def scholar_photos(db: Session, limit: int | None = None) -> dict:
    """Photos from the person's own Google Scholar profile (the dataset's verified Scholar link), for staff
    without a photo. Profile pages only, as Scholar's robots.txt allows; stops at the first block page."""
    import time
    cache = _load_cache()
    cache.setdefault("scholar", {})
    people = [p for p in db.scalars(select(PartnerFaculty).where(PartnerFaculty.google_scholar_url.is_not(None)))
              if not p.image_url and not found_photo(p, cache)]
    stats = Counter()
    with httpx.Client(headers={"User-Agent": config.HTTP_USER_AGENT}, follow_redirects=True, timeout=30) as c:
        try:
            robots = c.get("https://scholar.google.com/robots.txt").text
        except httpx.HTTPError:
            return {"error": "robots.txt not reachable"}
        # Google applies the most specific rule: "Allow: /citations?user=" beats "Disallow: /citations?", except the
        # listed "cstart=" and e-mail ("@") forms. Python's robotparser uses the first match, so check it here.
        if "Allow: /citations?user=" not in robots:
            return {"error": "robots.txt no longer allows profile pages"}
        for p in people[:limit]:
            uid = scholar_id(p.google_scholar_url)
            if not uid or uid in cache["scholar"]:
                continue
            url = f"https://scholar.google.com/citations?user={uid}&hl=en"
            if "cstart=" in url or "@" in url or "%40" in url:
                continue
            try:
                r = c.get(url)
            except httpx.HTTPError:
                stats["error"] += 1
                time.sleep(SCHOLAR_DELAY)
                continue
            if r.status_code in (403, 429) or "/sorry/" in str(r.url) or "gs_captcha" in r.text or "unusual traffic" in r.text:
                stats["stopped_by_block_page"] = 1
                break
            img = re.search(r'id="gsc_prf_pup-img"[^>]*src="([^"]+)"', r.text) or \
                re.search(r'src="([^"]+)"[^>]*id="gsc_prf_pup-img"', r.text)
            src = img.group(1).replace("&amp;", "&") if img else None
            if src and "avatar_scholar" not in src:
                cache["scholar"][uid] = urljoin("https://scholar.google.com/", src)
                cache["images"][cache["scholar"][uid]] = {"status": "unverified", "why": "scholar", "checked": date.today().isoformat()}
                stats["photo"] += 1
            else:
                cache["scholar"][uid] = None
                stats["no_photo"] += 1
            CACHE.write_text(json.dumps(cache), encoding="utf-8")
            time.sleep(SCHOLAR_DELAY)
    CACHE.write_text(json.dumps(cache), encoding="utf-8")
    return dict(stats)


def scholar_id(url: str | None) -> str | None:
    m = re.search(r"[?&]user=([\w-]+)", url or "")
    return m.group(1) if m else None


def found_photo(p, cache: dict) -> str | None:
    """A photo found earlier for this person, looked up by their profile link or Google Scholar ID (not by
    person ID, because a data collector may renumber the staff between updates)."""
    return (p.profile_url and cache["found_pages"].get(p.profile_url)) or cache["scholar"].get(scholar_id(p.google_scholar_url) or "")


def apply_photos(db: Session) -> dict:
    """Set image_url from the cache: drop broken links and shared placeholders, add photos found on profiles."""
    cache = _load_cache()
    if not cache["images"] and not cache["found_pages"] and not cache["scholar"]:
        return {}
    imgs = cache["images"]
    people = list(db.scalars(select(PartnerFaculty)))
    # the same image bytes used for 3+ different people is a placeholder, not a portrait
    owners = Counter()
    for p in people:
        url = p.image_url or found_photo(p, cache)
        if url and imgs.get(url, {}).get("sha"):
            owners[imgs[url]["sha"]] += 1
    stats = Counter()
    for p in people:
        url = p.image_url
        if url and url in imgs:
            res = imgs[url]
            if res["status"] == "bad" or (res.get("sha") and owners[res["sha"]] >= 3):
                p.image_url = None
                stats["removed_" + ("placeholder" if res.get("sha") else "broken")] += 1
        if not p.image_url and found_photo(p, cache):
            url = found_photo(p, cache)
            res = imgs.get(url, {})
            if not (res.get("sha") and owners[res["sha"]] >= 3) and len(url) <= 800:
                p.image_url = url
                stats["added_from_profile"] += 1
        stats["with_photo" if p.image_url else "without_photo"] += 1
    db.commit()
    return dict(stats)
