"""Report what is still missing in the partner-university data, per university and per person.

Usage:  .venv-local\\Scripts\\python scripts\\partner_data_gaps.py
Writes ALL_INSTITUTIONS_DATA\\data_gaps_<date>.xlsx (one sheet per data collector, one row per person with gaps)
and prints a summary. Run it after scripts\\import_partners.py so it reflects the current database.
"""
import json
import pathlib
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from urllib.parse import urlparse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from openpyxl import Workbook  # noqa: E402
from openpyxl.styles import Font, PatternFill  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app import config  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import PartnerFaculty, PartnerProject, PartnerPublication, PartnerUniversity  # noqa: E402
from app.partner_photos import CACHE  # noqa: E402

# who collected which university (folder names in ALL_INSTITUTIONS_DATA)
OWNER = {**{k: "Ali" for k in ("CIT", "EXC", "ICHEC", "IDEON", "IMC", "NARX", "UEXT", "UTP")},
         **{k: "Nasis" for k in ("APPSTATE", "AUC", "IUAD", "JGU", "KIMEP", "SCEM")},
         **{k: "Omari" for k in ("BATH", "LEEDS", "LIV", "UOTT")}}
# why photos could not be found automatically, per university (checked 24 Nov 2026)
PHOTO_NOTE = {
    "APPSTATE": "department sites refuse automated requests (HTTP 403)",
    "UEXT": "no profile links in the data, and uexternado.edu.co blocks automated requests",
    "UTP": "profile site khub.utp.edu.my does not respond; the staff directory has no photos",
    "CIT": "citchennai.edu.in robots.txt forbids AI crawlers",
    "AUC": "AUC publishes no staff photos; the CV links in the data now return 404",
    "UOTT": "many dataset links serve the same 'no photo' placeholder",
    "LIV": "many dataset links serve the same 'no photo' placeholder",
    "NARX": "half the staff have no profile link",
    "SCEM": "no profile link for these staff",
}


def main():
    db = SessionLocal()
    unis = {u.key: u for u in db.scalars(select(PartnerUniversity))}
    n_pubs = dict(db.execute(select(PartnerPublication.faculty_id, func.count()).group_by(PartnerPublication.faculty_id)).all())
    n_abs = dict(db.execute(select(PartnerPublication.faculty_id, func.count())
                            .where(PartnerPublication.abstract.is_not(None)).group_by(PartnerPublication.faculty_id)).all())
    n_proj = dict(db.execute(select(PartnerProject.faculty_id, func.count()).group_by(PartnerProject.faculty_id)).all())
    try:
        pages = json.loads(CACHE.read_text(encoding="utf-8")).get("pages", {})
    except (OSError, ValueError):
        pages = {}

    stats = defaultdict(Counter)
    rows = defaultdict(list)
    for p in db.scalars(select(PartnerFaculty).order_by(PartnerFaculty.partner_key, PartnerFaculty.id)):
        k = p.partner_key
        s = stats[k]
        s["staff"] += 1
        interests = p.research_interests or []
        evidence = interests or p.research_keywords or p.openalex_topics or n_pubs.get(p.id) or n_proj.get(p.id)
        gaps = []
        if not evidence:
            gaps.append("NO RESEARCH DATA (cannot be matched)")
            s["no_research_data"] += 1
        if not interests:
            gaps.append("research interests")
            s["no_interests"] += 1
        elif len(interests) == 1 and len(interests[0].split()) <= 3:
            gaps.append("only one short interest (add 3-8 specific phrases)")
            s["one_short_interest"] += 1
        elif any(len(i) > 300 for i in interests):
            gaps.append("interest is a long paragraph (split into short phrases)")
            s["paragraph_interest"] += 1
        if not n_pubs.get(p.id):
            gaps.append("publications")
            s["no_publications"] += 1
        elif not n_abs.get(p.id):
            s["pubs_without_any_abstract"] += 1
        if not p.image_url:
            gaps.append("photo")
            s["no_photo"] += 1
        if not p.email:
            gaps.append("email")
            s["no_email"] += 1
        if not p.profile_url:
            gaps.append("official profile link")
            s["no_profile_link"] += 1
        elif str(pages.get(p.profile_url, {}).get("status")) == "404":
            gaps.append("profile link is broken (404)")
            s["broken_profile_link"] += 1
        if not p.orcid_url:
            s["no_orcid"] += 1
        if not p.title:
            gaps.append("job title")
            s["no_title"] += 1
        if not (p.department or p.school):
            gaps.append("department / school")
            s["no_department"] += 1
        if p.google_scholar_url and (len(p.google_scholar_url) > 120 or "gmla=" in p.google_scholar_url):
            gaps.append("Google Scholar link has session text (use citations?user=ID)")
            s["messy_scholar_link"] += 1
        if gaps:
            rows[OWNER.get(k, "Other")].append([k, unis[k].name if k in unis else k, p.id, p.full_name,
                                                "; ".join(gaps), p.profile_url or "", p.orcid_url or ""])

    # dataset-level issues
    root = pathlib.Path(config.PARTNER_DATA_DIR)
    file_issues = defaultdict(list)
    for summ in list(root.rglob("summary.json")) + list(root.rglob("summary_*.json")):
        try:
            d = json.loads(summ.read_text(encoding="utf-8-sig"))
        except ValueError:
            continue
        code = d.get("code") or d.get("institution_code") or d.get("institution")
        if not code or code not in OWNER:
            continue
        miss = [f for f in ("country", "website") if not d.get(f)]
        if miss:
            file_issues[code].append(f"summary file has no {' or '.join(miss)}")
    for fac in root.rglob("faculty_*.json"):
        text = fac.read_text(encoding="utf-8-sig")
        n_none = len(re.findall(r'":\s*"None"', text))
        if n_none:
            code = fac.stem.split("_", 1)[1].upper()
            code = {"AUC": "AUC", "JGU": "JGU"}.get(code, code)
            file_issues[code].append(f'{n_none} fields contain the text "None" instead of being blank')

    wb = Workbook()
    wb.remove(wb.active)
    head = PatternFill("solid", fgColor="AC100F")
    summary = wb.create_sheet("Summary")
    cols = ["staff", "no_research_data", "no_interests", "one_short_interest", "paragraph_interest", "no_publications",
            "pubs_without_any_abstract", "no_photo", "no_email", "no_profile_link", "broken_profile_link", "no_orcid",
            "no_title", "no_department", "messy_scholar_link"]
    summary.append(["Collector", "Code", "University"] + [c.replace("_", " ") for c in cols] + ["Photo note", "File issues"])
    for owner in ("Ali", "Nasis", "Omari"):
        for k in sorted(x for x, o in OWNER.items() if o == owner):
            if k not in stats:
                continue
            summary.append([owner, k, unis[k].name if k in unis else k] + [stats[k][c] for c in cols] +
                           [PHOTO_NOTE.get(k, ""), "; ".join(file_issues.get(k, []))])
    for owner in ("Ali", "Nasis", "Omari"):
        ws = wb.create_sheet(owner)
        ws.append(["Code", "University", "Person ID", "Name", "Missing or to fix", "Official profile", "ORCID"])
        for r in rows[owner]:
            ws.append(r)
    for ws in wb.worksheets:
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), head
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = min(60, max(10, max(len(str(c.value or "")) for c in col[:200]) + 2))
    out = root / f"data_gaps_{date.today().isoformat()}.xlsx"
    wb.save(out)

    print(f"Saved {out}")
    for owner in ("Ali", "Nasis", "Omari"):
        print(f"\n=== {owner}")
        for k in sorted(x for x, o in OWNER.items() if o == owner):
            if k not in stats:
                print(f"  {k}: not imported (excluded)" if k == "IDEON" else f"  {k}: not found")
                continue
            s = stats[k]
            print(f"  {k} {unis[k].name}: staff {s['staff']} | no research data {s['no_research_data']} | no interests "
                  f"{s['no_interests']} (one short {s['one_short_interest']}, paragraph {s['paragraph_interest']}) | no pubs "
                  f"{s['no_publications']} | no photo {s['no_photo']} | no email {s['no_email']} | no profile link "
                  f"{s['no_profile_link']} (broken {s['broken_profile_link']}) | no ORCID {s['no_orcid']} | no title "
                  f"{s['no_title']} | messy Scholar {s['messy_scholar_link']}")
            for issue in file_issues.get(k, []):
                print(f"      file: {issue}")


if __name__ == "__main__":
    main()
