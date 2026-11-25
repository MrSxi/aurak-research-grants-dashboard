"""Import the partner-university datasets (public staff profiles, publications, past grants and projects).

The datasets were collected per university in two layouts:
- the AURAK layout (folders ending in _dataset with faculty.json, publications.json, projects.json, grants.json,
  summary.json), and
- a compact layout (faculty_<code>.json, publications_<code>.json, summary_<code>.json), sometimes still zipped.
Both are read from config.PARTNER_DATA_DIR. Re-running replaces each university's rows with the current files.
"""
import json
import logging
import re
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

from sqlalchemy import delete, insert
from sqlalchemy.orm import Session

from app import config
from app.models import PartnerFaculty, PartnerProject, PartnerPublication, PartnerUniversity
from app.util import clean_doi

log = logging.getLogger("partners")

# Organisations in the data folder that are not universities (the partner list is universities only for now)
EXCLUDED = {"IDEON"}

# Country and website for datasets whose summary does not state them
COUNTRY = {"CIT": "India", "EXC": "France", "ICHEC": "Belgium", "IMC": "Austria", "NARX": "Kazakhstan",
           "UEXT": "Colombia", "UTP": "Malaysia", "APPSTATE": "United States", "AUC": "Cyprus", "IUAD": "Italy",
           "JGU": "India", "KIMEP": "Kazakhstan", "SCEM": "India"}
WEBSITE = {"CIT": "https://www.citchennai.edu.in", "EXC": "https://www.excelia-group.com", "ICHEC": "https://www.ichec.be",
           "IMC": "https://www.imc.ac.at", "NARX": "https://narxoz.edu.kz", "UEXT": "https://www.uexternado.edu.co",
           "UTP": "https://www.utp.edu.my", "APPSTATE": "https://www.appstate.edu", "AUC": "https://aucy.ac.cy",
           "IUAD": "https://www.accademiamoda.it", "JGU": "https://jgu.edu.in", "KIMEP": "https://www.kimep.kz",
           "SCEM": "https://www.sahyadri.edu.in"}

_NULLS = {"", "none", "null", "nan", "unknown", "[]", "n/a"}
_PLACEHOLDER = re.compile(r"placeholder|default|no[-_]?image|no[-_]?photo|nophoto|silhouette|blank|dummy|avatar|"
                          r"anonymous|missing|person[-_]icon|user[-_]?icon", re.I)


def blank(v):
    if v is None or isinstance(v, (list, dict)) and not v:
        return None
    if isinstance(v, str) and v.strip().lower() in _NULLS:
        return None
    return v.strip() if isinstance(v, str) else v


def as_list(v, sep=";") -> list[str]:
    """A list, a JSON-encoded list, or a separated string -> clean list of strings."""
    if blank(v) is None:
        return []
    if isinstance(v, str):
        s = v.strip()
        if s.startswith("["):
            try:
                v = json.loads(s)
            except ValueError:
                v = [x for x in re.split(r"[;\n]", s.strip("[]")) if x]
        else:
            v = s.split(sep)
    out = []
    for x in v:
        x = str(x).strip().strip("'\"").strip()
        if x and x.lower() not in _NULLS and x not in out:
            out.append(x)
    return out


def _int(v):
    try:
        return int(str(v).strip()[:4])
    except (TypeError, ValueError):
        return None


def _load(p: Path):
    d = json.loads(p.read_text(encoding="utf-8-sig"))
    if isinstance(d, dict):  # some files wrap the rows
        d = next((v for v in d.values() if isinstance(v, list)), [])
    return d


def _extract_zips(root: Path):
    for z in root.rglob("*.zip"):
        target = z.parent / "extracted" / z.stem
        if not target.exists():
            with zipfile.ZipFile(z) as zf:
                for name in zf.namelist():  # refuse paths that would leave the target folder
                    if name.startswith(("/", "\\")) or ".." in Path(name).parts:
                        raise ValueError(f"Unsafe path {name!r} in {z.name}")
                zf.extractall(target)
            log.info("Extracted %s", z.name)


def find_datasets(root: Path | None = None) -> list[dict]:
    """Every partner dataset in the folder: {"layout", "dir", "files"}."""
    root = Path(root or config.PARTNER_DATA_DIR)
    if not root.exists():
        return []
    _extract_zips(root)
    found = []
    for summ in sorted(root.rglob("summary.json")):
        d = summ.parent
        if (d / "faculty.json").exists():
            found.append({"layout": "aurak", "dir": d, "faculty": d / "faculty.json", "publications": d / "publications.json",
                          "projects": d / "projects.json", "grants": d / "grants.json", "summary": summ,
                          "sources": d / "sources.json", "readme": d / "README.md"})
    for fac in sorted(root.rglob("faculty_*.json")):
        code = fac.stem.split("_", 1)[1]
        if code == "completed":  # AURAK's own dataset, kept in the same folder for reference
            continue
        d = fac.parent
        found.append({"layout": "compact", "dir": d, "faculty": fac, "publications": d / f"publications_{code}.json",
                      "summary": d / f"summary_{code}.json", "sources": d / f"sources_{code}.json"})
    return found


def _good_image(url, shared: Counter) -> str | None:
    url = blank(url)
    if not url or not url.startswith("http") or url.endswith("/") or shared[url] >= 3:
        return None
    path = url.split("?")[0].rsplit("/", 1)[-1]
    return None if _PLACEHOLDER.search(path) else url


def _fit(table, row: dict) -> dict:
    """Trim strings to the column sizes (a few scraped URLs and titles are longer than any sensible limit)."""
    for col in table.__table__.columns:
        n = getattr(col.type, "length", None)
        v = row.get(col.key)
        if n and isinstance(v, str) and len(v) > n:
            row[col.key] = None if col.key.endswith("url") else v[:n - 1] + "…"
    return row


def _sources_note(p: Path | None) -> str | None:
    if not p or not p.exists():
        return None
    lines = []
    for r in _load(p):
        name = blank(r.get("source_name")) or blank(r.get("school")) or blank(r.get("source_type"))
        url = blank(r.get("url")) or blank(r.get("source_url"))
        if url and not any(url == u for _, u in lines):
            lines.append((name or "Source", url))
    return "\n".join(f"{n} | {u}" for n, u in lines[:12]) or None


def _pick_datasets(root: Path | None) -> list[tuple[str, dict, list]]:
    """One dataset per university. If a university appears twice (an old extracted copy next to a new one),
    keep the one with the newest checked_date, then the newest faculty file."""
    best = {}
    for ds in find_datasets(root):
        fac_rows = _load(ds["faculty"])
        if not fac_rows or "_FAC_" not in str(fac_rows[0].get("faculty_id")):
            continue  # partner IDs carry the university code (BATH_FAC_0001); plain FAC_ IDs are AURAK's
        key = fac_rows[0]["faculty_id"].split("_FAC_")[0]
        summ = json.loads(ds["summary"].read_text(encoding="utf-8-sig")) if ds["summary"].exists() else {}
        rank = (str(summ.get("checked_date") or ""), ds["faculty"].stat().st_mtime)
        if key in best:
            log.warning("%s appears twice: %s and %s. Using the newer one.", key, best[key][0]["dir"], ds["dir"])
            if rank <= best[key][2]:
                continue
        best[key] = (ds, fac_rows, rank)
    return [(k, ds, rows) for k, (ds, rows, _) in best.items()]


def import_partners(db: Session, root: Path | None = None) -> dict:
    counts = {}
    for key, ds, fac_rows in _pick_datasets(root):
        if key in EXCLUDED:
            log.info("Skipping %s (not a university)", key)
            continue
        summ = json.loads(ds["summary"].read_text(encoding="utf-8-sig")) if ds["summary"].exists() else {}
        name = blank(summ.get("institution_name")) or blank(summ.get("institution")) or key
        if name == key and fac_rows[0].get("institution_name"):
            name = fac_rows[0]["institution_name"]

        shared = Counter(blank(r.get("profile_image_url")) for r in fac_rows)
        people = []
        for r in fac_rows:
            school = blank(r.get("school"))
            topics = as_list(r.get("openalex_topics"))
            keywords = as_list(r.get("research_keywords"))
            people.append(dict(
                id=r["faculty_id"], partner_key=key, full_name=(blank(r.get("full_name")) or r["faculty_id"])[:200],
                title=(blank(r.get("title")) or None) and str(r["title"])[:500],
                school=None if school in (None, name) else school[:300],
                department=(blank(r.get("department")) or None) and str(r["department"])[:300],
                email=(blank(r.get("email")) or None) and str(r["email"])[:200],
                profile_url=(blank(r.get("faculty_profile_url")) or None) and str(r["faculty_profile_url"])[:800],
                image_url=_good_image(r.get("profile_image_url"), shared),
                biography=blank(r.get("biography")), education=blank(r.get("education")) if not str(
                    r.get("education") or "").startswith("[") else ("; ".join(as_list(r.get("education"))) or None),
                research_interests=as_list(r.get("research_interests")),
                research_keywords=[k for k in keywords if k not in topics][:40], openalex_topics=topics[:15],
                orcid_url=blank(r.get("orcid_url")),
                scopus_urls=as_list(r.get("scopus_urls")) or ([r["scopus_url"]] if blank(r.get("scopus_url")) else []),
                google_scholar_url=blank(r.get("google_scholar_url")),
                openalex_id=blank(r.get("openalex_author_id")), source_url=blank(r.get("source_url")), visible=True))
        ids = {p["id"] for p in people}

        pubs = []
        if ds["publications"].exists():
            for r in _load(ds["publications"]):
                if r.get("faculty_id") not in ids or not blank(r.get("title")):
                    continue
                url = blank(r.get("publication_url")) or blank(r.get("url")) or blank(r.get("openalex_work_id"))
                pubs.append(dict(
                    dataset_id=r["publication_id"][:40], faculty_id=r["faculty_id"], title=r["title"].strip(),
                    venue=((blank(r.get("venue")) or blank(r.get("journal_conference"))) or None) and
                    str(blank(r.get("venue")) or blank(r.get("journal_conference")))[:500],
                    year=_int(r.get("year") or r.get("publication_year")), authors=blank(r.get("authors")),
                    abstract=blank(r.get("abstract")) or blank(r.get("abstract_excerpt")),
                    doi=clean_doi(blank(r.get("doi"))), url=url and str(url)[:2000],
                    citation_count=_int(r.get("citation_count")) if str(r.get("citation_count") or "").isdigit() else None))
        projects = []
        for kind, fname in (("project", "projects"), ("grant", "grants")):
            p = ds.get(fname)
            if not p or not p.exists():
                continue
            for r in _load(p):
                title = blank(r.get("project_title")) or blank(r.get("grant_title"))
                if r.get("faculty_id") not in ids or not title:
                    continue
                pid = r.get("project_id") or r.get("grant_id")
                projects.append(dict(
                    id=str(pid)[:40], faculty_id=r["faculty_id"], kind=kind, title=title,
                    funder=(blank(r.get("funding_agency")) or None) and str(r["funding_agency"])[:300],
                    amount_text=(blank(r.get("amount")) or None) and str(r["amount"])[:100],
                    year=(blank(r.get("year")) or (str(r.get("start_date") or "")[:4] or None)),
                    description=blank(r.get("description")), source_url=blank(r.get("source_url"))))
        projects = list({p["id"]: p for p in projects}.values())

        # replace this university's rows
        old = [i for (i,) in db.query(PartnerFaculty.id).filter(PartnerFaculty.partner_key == key)]
        for i in range(0, len(old), 500):
            chunk = old[i:i + 500]
            db.execute(delete(PartnerPublication).where(PartnerPublication.faculty_id.in_(chunk)))
            db.execute(delete(PartnerProject).where(PartnerProject.faculty_id.in_(chunk)))
        db.execute(delete(PartnerFaculty).where(PartnerFaculty.partner_key == key))
        db.merge(PartnerUniversity(
            key=key, name=name[:300], country=blank(summ.get("country")) or COUNTRY.get(key),
            website=blank(summ.get("website")) or WEBSITE.get(key), source_note=_sources_note(ds.get("sources")),
            checked_date=blank(summ.get("checked_date")) or blank(summ.get("run_date")) or blank(summ.get("cleaned_on")),
            faculty_count=len(people), publication_count=len(pubs), visible=True, imported_at=datetime.utcnow()))
        db.flush()
        for table, rows in ((PartnerFaculty, people), (PartnerPublication, pubs), (PartnerProject, projects)):
            rows = [_fit(table, r) for r in rows]
            for i in range(0, len(rows), 1000):
                db.execute(insert(table), rows[i:i + 1000])
        db.commit()
        counts[key] = {"faculty": len(people), "publications": len(pubs), "projects": len(projects),
                       "photos": sum(1 for p in people if p["image_url"])}
        log.info("%s %s: %s", key, name, counts[key])
    return counts
