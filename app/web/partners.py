"""Partner universities: list, university page with its staff, and staff profiles (external collaborators)."""
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, or_, select, true
from sqlalchemy.orm import Session

from app.auth import require
from app.db import get_db
from app.models import Grant, PartnerFaculty, PartnerProject, PartnerPublication, PartnerUniversity
from app.services.matching import engine, partner_engine
from app.web.common import render

router = APIRouter()
PER_PAGE = 48


def visible_unis(db: Session) -> dict:
    return {u.key: u for u in db.scalars(select(PartnerUniversity).where(PartnerUniversity.visible == true())
                                         .order_by(PartnerUniversity.name))}


def org_label(u) -> str:
    """"University of Bath · United Kingdom" for match cards and lists."""
    if u is None:
        return ""
    return u.name + (f" · {u.country}" if u.country else "")


def partner_people(db: Session, ids: list[str]) -> dict:
    """{id: PartnerFaculty} for match lists."""
    out = {}
    for i in range(0, len(ids), 500):
        for p in db.scalars(select(PartnerFaculty).where(PartnerFaculty.id.in_(ids[i:i + 500]))):
            out[p.id] = p
    return out


def profile_text(p: PartnerFaculty, pubs: list) -> str:
    """Short research summary of a partner person, used to find AURAK researchers with similar work."""
    parts = list(p.research_interests or [])[:6] + list(p.research_keywords or [])[:10] + list(p.openalex_topics or [])[:6]
    parts += [x.title for x in pubs[:5]]
    return ". ".join(parts)[:1200]


@router.get("/partners")
def partners(request: Request, db: Session = Depends(get_db)):
    user = require(request, db)
    unis = list(visible_unis(db).values())
    # largest schools/departments per university, for the cards
    areas = {}
    for key, dept, n in db.execute(select(PartnerFaculty.partner_key, func.coalesce(PartnerFaculty.school,
                                                                                    PartnerFaculty.department),
                                          func.count()).where(PartnerFaculty.visible == true())
                                   .group_by(PartnerFaculty.partner_key,
                                             func.coalesce(PartnerFaculty.school, PartnerFaculty.department))):
        if dept:
            areas.setdefault(key, []).append((n, dept))
    areas = {k: [d for n, d in sorted(v, key=lambda x: (-x[0], x[1]))[:4]] for k, v in areas.items()}
    countries = sorted({u.country for u in unis if u.country})
    totals = {"universities": len(unis), "countries": len(countries), "staff": sum(u.faculty_count for u in unis),
              "publications": sum(u.publication_count for u in unis)}
    return render(request, db, user, "partners.html", active="/partners", unis=unis, areas=areas, totals=totals,
                  countries=countries)


@router.get("/partners/people/{pid}")
def partner_person(pid: str, request: Request, db: Session = Depends(get_db)):
    user = require(request, db)
    p = db.get(PartnerFaculty, pid)
    unis = visible_unis(db)
    if p is None or not p.visible or p.partner_key not in unis:
        raise HTTPException(404)
    pubs = list(db.scalars(select(PartnerPublication).where(PartnerPublication.faculty_id == pid)
                           .order_by(func.coalesce(PartnerPublication.year, 0).desc(), PartnerPublication.id)))
    projects = list(db.scalars(select(PartnerProject).where(PartnerProject.faculty_id == pid)
                               .order_by(PartnerProject.kind, PartnerProject.year.desc(), PartnerProject.id)))
    matched, index_ready = [], partner_engine.ready
    if index_ready:
        for gid, score, ev in partner_engine.grants_for_person(db, "partner", pid, limit=10):
            g = db.get(Grant, gid)
            if g and not g.hidden and g.status != "closed":
                matched.append((g, score, ev))
            if len(matched) >= 10:
                break
    similar = []
    text = profile_text(p, pubs)
    if text and engine.ready:
        from app.models import Faculty
        for (ptype, fid), score, _ in engine.score_text(db, text)[:12]:
            if ptype == "faculty":
                f = db.get(Faculty, fid)
                if f and f.visible:
                    similar.append((f, score))
            if len(similar) >= 5:
                break
    return render(request, db, user, "partner_person.html", active="/partners", person=p, uni=unis[p.partner_key],
                  pubs=pubs, projects=projects, matched=matched, similar=similar, index_ready=index_ready)


@router.get("/partners/{key}")
def partner_university(key: str, request: Request, q: str = "", school: str = "", page: int = 1,
                       db: Session = Depends(get_db)):
    user = require(request, db)
    u = visible_unis(db).get(key)
    if u is None:
        raise HTTPException(404, "Partner university not found")
    base = select(PartnerFaculty).where(PartnerFaculty.partner_key == key, PartnerFaculty.visible == true())
    schools = sorted({s for (s,) in db.execute(select(func.coalesce(PartnerFaculty.school, PartnerFaculty.department))
                                               .where(PartnerFaculty.partner_key == key,
                                                      PartnerFaculty.visible == true()).distinct()) if s})
    query = base
    if school:
        query = query.where(or_(PartnerFaculty.school == school, PartnerFaculty.department == school))
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(PartnerFaculty.full_name.ilike(like), PartnerFaculty.department.ilike(like),
                                PartnerFaculty.title.ilike(like), PartnerFaculty.school.ilike(like)))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = max(1, page)
    rows = list(db.scalars(query.order_by(PartnerFaculty.full_name, PartnerFaculty.id)
                           .offset((page - 1) * PER_PAGE).limit(PER_PAGE)))
    n_pubs = {}
    if rows:
        n_pubs = dict(db.execute(select(PartnerPublication.faculty_id, func.count())
                                 .where(PartnerPublication.faculty_id.in_([r.id for r in rows]))
                                 .group_by(PartnerPublication.faculty_id)).all())
    with_photo = db.scalar(select(func.count()).select_from(base.where(PartnerFaculty.image_url.is_not(None)).subquery()))
    sources = [line.split(" | ", 1) for line in (u.source_note or "").splitlines() if " | " in line]
    args = {k: v for k, v in (("q", q.strip()), ("school", school)) if v}
    return render(request, db, user, "partner.html", active="/partners", uni=u, rows=rows, total=total, page=page,
                  pages=(total + PER_PAGE - 1) // PER_PAGE, q=q.strip(), school=school, schools=schools,
                  n_pubs=n_pubs, with_photo=with_photo or 0, sources=sources, qs=urlencode(args),
                  export_qs=urlencode(args))
