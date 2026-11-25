"""Matching engine shared by every view and the chatbot.

People (faculty, and students with approved evidence) are represented by many small evidence
items (each interest, topic, keyword, publication and past grant/project), each embedded with a
local sentence-transformers model. A grant is embedded once. For a grant and a person the score
per component is the best item similarity (publications: mean of the top 3), and the final match
score is a weighted mean over the components the person has, with weights from config.
Every score comes with the evidence items that produced it.
"""
import logging
import re
import threading
from collections import defaultdict
from datetime import datetime

import numpy as np
from sqlalchemy import delete, false, insert, select, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import config
from app.models import (Award, Embedding, Faculty, Grant, Interest, Match, PartnerFaculty, PartnerProject,
                        PartnerPublication, PartnerUniversity, Project, Publication, Student)
from app.util import norm_text, sha

log = logging.getLogger("matching")

COMPONENTS = {
    "interests": ("Research interests", lambda: config.MATCH_WEIGHT_INTERESTS),
    "publications": ("Publications", lambda: config.MATCH_WEIGHT_PUBLICATIONS),
    "topics": ("OpenAlex research topics", lambda: config.MATCH_WEIGHT_TOPICS),
    "past_grants": ("Past grants & projects", lambda: config.MATCH_WEIGHT_PAST_GRANTS),
    "keywords": ("Keywords", lambda: config.MATCH_WEIGHT_KEYWORDS),
}
COMP_KEYS = list(COMPONENTS)


LEX_SCORE = 0.62  # similarity credited when a person's interest/keyword phrase appears verbatim in the grant text
GENERIC = {"management", "leadership", "education", "modeling", "modelling", "security", "development", "innovation",
           "technology", "engineering", "research", "analysis", "assessment", "communication", "performance",
           "evaluation", "simulation", "optimization", "optimisation", "materials", "systems", "design", "teaching",
           "learning", "health", "energy", "data", "policy", "economics", "marketing", "finance", "planning", "networks"}
LEAD_INS = re.compile(r"^.*?(research (interests?|focus(es)?|centers on|areas?)( are| is| include| includes| on| in)?|"
                      r"interests? (include|are|in)|focus(es|ed)? on|specializ\w+ in)\s*:?\s*", re.I)


def split_phrases(text: str) -> list[str]:
    """Long interest statements (whole sentences in the dataset) become short phrases for matching."""
    text = (text or "").strip()
    if len(text) <= 60:
        return [text] if text else []
    out = []
    for sentence in re.split(r"(?<=[.;:])\s+|\n", text):
        sentence = LEAD_INS.sub("", sentence)
        for frag in re.split(r",|;|\band\b|\bincluding\b|\bsuch as\b|\bwith particular interests in\b|\(|\)", sentence):
            frag = frag.strip(" .:-–\t")
            if 3 <= len(frag) <= 70 and not re.match(r"^(dr|prof|he|she|his|her|my|i|there|previously)\b", frag, re.I):
                out.append(frag)
    return list(dict.fromkeys(out))[:20] or [text[:200]]


def lexical_ok(phrase: str) -> bool:
    words = phrase.split()
    if len(words) >= 2:
        return len(words) <= 6 and not all(w in GENERIC for w in words)
    return len(phrase) >= 7 and phrase not in GENERIC


def ngrams(text: str, n: int = 4) -> set:
    toks = norm_text(text).split()
    return {" ".join(toks[i:i + k]) for k in range(1, n + 1) for i in range(len(toks) - k + 1)}


def grant_text(g: Grant) -> str:
    parts = [g.title or "", " ".join(g.research_areas or []), " ".join(g.keywords or []), (g.description or "")[:1500]]
    return ". ".join(p for p in parts if p).strip()


class Engine:
    kind = "internal"  # AURAK faculty and students

    def __init__(self):
        self._model = None
        self._lock = threading.RLock()
        self.people: list[tuple[str, str]] = []      # (type, id)
        self.people_meta: dict = {}
        self.item_vecs = np.zeros((0, 384), dtype=np.float32)
        self.item_person = np.zeros(0, dtype=np.int32)
        self.item_comp = np.zeros(0, dtype=np.int8)
        self.item_label: list[str] = []
        self.item_extra: list[dict] = []
        self.grant_ids: list[int] = []
        self.grant_vecs = np.zeros((0, 384), dtype=np.float32)
        self.person_index: dict = {}
        self.ready = False

    # ---------- embeddings ----------
    @property
    def model(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            log.info("Loading embedding model %s", config.EMBEDDING_MODEL)
            self._model = SentenceTransformer(config.EMBEDDING_MODEL, device="cpu")
        return self._model

    def embed(self, db: Session, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 384), dtype=np.float32)
        keys = [sha(config.EMBEDDING_MODEL + "|" + t) for t in texts]
        cached = {}
        uniq = list(dict.fromkeys(keys))
        for i in range(0, len(uniq), 500):
            for e in db.scalars(select(Embedding).where(Embedding.text_hash.in_(uniq[i:i + 500]))):
                cached[e.text_hash] = np.frombuffer(e.vector, dtype=np.float32)
        missing = {k: t for k, t in zip(keys, texts) if k not in cached}
        if missing and len(missing) <= 2000:
            log.info("Embedding %d new texts", len(missing))
            vecs = self.model.encode(list(missing.values()), batch_size=64, normalize_embeddings=True,
                                     show_progress_bar=False).astype(np.float32)
            for k, v in zip(missing.keys(), vecs):
                cached[k] = v
                db.merge(Embedding(text_hash=k, model=config.EMBEDDING_MODEL, vector=v.tobytes()))
            db.commit()
        elif missing:
            # large first-time loads (partner universities): encode and store in chunks, so progress is saved
            todo = list(missing.items())
            log.info("Embedding %d new texts in chunks", len(todo))
            for start in range(0, len(todo), 2048):
                part = todo[start:start + 2048]
                vecs = self.model.encode([t for _, t in part], batch_size=64, normalize_embeddings=True,
                                         show_progress_bar=False).astype(np.float32)
                rows = []
                for (k, _), v in zip(part, vecs):
                    cached[k] = v
                    rows.append({"text_hash": k, "model": config.EMBEDDING_MODEL, "vector": v.tobytes()})
                try:
                    db.execute(insert(Embedding), rows)
                    db.commit()
                except IntegrityError:  # another process stored some of them meanwhile
                    db.rollback()
                    for r in rows:
                        db.merge(Embedding(**r))
                    db.commit()
                log.info("Embedded %d / %d", min(start + 2048, len(todo)), len(todo))
        return np.stack([cached[k] for k in keys])

    def embed_one(self, db: Session, text: str) -> np.ndarray:
        return self.embed(db, [text])[0]

    # ---------- index ----------
    def rebuild(self, db: Session):
        with self._lock:
            self._build_people(db)
            self._build_grants(db)
            self.ready = True

    def _build_people(self, db: Session):
        items = []  # (person_idx, comp, text_to_embed, label, extra)
        people, meta = [], {}

        def add_person(ptype, pid, name, school, dept):
            people.append((ptype, pid))
            meta[(ptype, pid)] = {"name": name, "school": school, "department": dept}
            return len(people) - 1

        interests = defaultdict(list)
        for i in db.scalars(select(Interest).where(Interest.status == "approved")):
            interests[(i.owner_type, i.owner_id)].append(i.text)
        pubs = defaultdict(list)
        for p in db.scalars(select(Publication).where(Publication.status == "approved")):
            pubs[(p.owner_type, p.owner_id)].append(p)
        awards = defaultdict(list)
        for a in db.scalars(select(Award)):
            awards[a.faculty_id].append(a)
        projects = defaultdict(list)
        for p in db.scalars(select(Project)):
            projects[p.faculty_id].append(p)

        def add_common(idx, key, extra_keywords=(), topics=()):
            seen = set()
            for t in interests.get(key, []):
                for frag in split_phrases(t):
                    seen.add(norm_text(frag))
                    items.append((idx, "interests", frag, frag, {"phrase": norm_text(frag)}))
            for t in topics:
                items.append((idx, "topics", t, t, {"phrase": norm_text(t)}))
            kw_seen = set(seen)
            pub_kws = []
            for p in pubs.get(key, []):
                text = p.title + (". " + p.abstract[:700] if p.abstract else "")
                label = f"{p.title}" + (f" ({p.year})" if p.year else "")
                items.append((idx, "publications", text, label, {"pub_id": p.id, "url": p.url}))
                pub_kws += p.keywords or []
            for raw in list(extra_keywords) + pub_kws:
                for k in split_phrases(raw):
                    n = norm_text(k)
                    if n and n not in kw_seen:
                        kw_seen.add(n)
                        items.append((idx, "keywords", k, k, {"phrase": n}))

        for f in db.scalars(select(Faculty).where(Faculty.visible == true()).order_by(Faculty.id)):
            idx = add_person("faculty", f.id, f.full_name, f.school, f.department)
            add_common(idx, ("faculty", f.id), f.research_keywords or [], f.openalex_topics or [])
            for a in awards.get(f.id, []):
                text = f"{a.title}. {a.funder or ''}. {a.description or ''}"[:800]
                items.append((idx, "past_grants", text, f"{a.title}" + (f" — {a.funder}" if a.funder else ""),
                              {"funder": a.funder, "kind": "grant"}))
            for p in projects.get(f.id, []):
                items.append((idx, "past_grants", f"{p.title}. {p.description or ''}"[:800], f"Project: {p.title}",
                              {"kind": "project"}))
        for s in db.scalars(select(Student).where(Student.visible == true()).order_by(Student.id)):
            key = ("student", str(s.id))
            if not interests.get(key) and not pubs.get(key):
                continue  # only students with approved evidence are matched
            idx = add_person("student", str(s.id), s.full_name, s.school, s.major)
            add_common(idx, key)

        vecs = self.embed(db, [t for _, _, t, _, _ in items])
        order = sorted(range(len(items)), key=lambda i: (items[i][0], COMP_KEYS.index(items[i][1])))
        self._set_index(people, meta,
                        vecs[order] if len(order) else np.zeros((0, 384), dtype=np.float32),
                        np.array([items[i][0] for i in order], dtype=np.int32),
                        np.array([COMP_KEYS.index(items[i][1]) for i in order], dtype=np.int8),
                        [items[i][3] for i in order], [items[i][4] for i in order])

    def _set_index(self, people, meta, vecs, item_person, item_comp, labels, extras):
        """Install a people index (items sorted by person, then component)."""
        self.people, self.people_meta = people, meta
        self.person_index = {p: i for i, p in enumerate(people)}
        self.item_vecs, self.item_person, self.item_comp = vecs, item_person, item_comp
        self.item_label, self.item_extra = labels, extras
        self.phrase_index = defaultdict(list)
        for pos, ex in enumerate(self.item_extra):
            ph = ex.get("phrase")
            if ph and lexical_ok(ph):
                self.phrase_index[ph].append(pos)
        # contiguous (person, comp) groups for vectorised aggregation
        keys = self.item_person.astype(np.int64) * 10 + self.item_comp
        self.group_starts = np.flatnonzero(np.r_[True, keys[1:] != keys[:-1]]) if len(keys) else np.zeros(0, int)
        self.group_person = self.item_person[self.group_starts] if len(keys) else np.zeros(0, int)
        self.group_comp = self.item_comp[self.group_starts] if len(keys) else np.zeros(0, int)
        self.group_ends = np.r_[self.group_starts[1:], len(keys)] if len(keys) else np.zeros(0, int)
        log.info("%s index: %d people, %d evidence items", self.kind, len(people), len(item_person))

    def person_range(self, pi: int) -> tuple[int, int]:
        """A person's items are contiguous: [start, end)."""
        return (int(np.searchsorted(self.item_person, pi, "left")),
                int(np.searchsorted(self.item_person, pi, "right")))

    def match_types(self):
        return (("faculty", config.MATCH_TOP_FACULTY), ("student", config.MATCH_TOP_STUDENTS))

    def _order(self, final: np.ndarray, comp: np.ndarray) -> np.ndarray:
        """People indices, best match first."""
        return np.argsort(-final)

    def _build_grants(self, db: Session):
        grants = list(db.scalars(select(Grant).where(Grant.hidden == false()).order_by(Grant.id)))
        self.grant_ids = [g.id for g in grants]
        texts = [grant_text(g) for g in grants]
        self.grant_vecs = self.embed(db, texts)
        self.grant_ngrams = [ngrams(t) for t in texts]

    def _lexical(self, sims: np.ndarray, ngram_sets: list) -> list[set]:
        """Credit exact phrase matches: an interest/keyword phrase printed in the grant text."""
        hits = []
        for qi, grams in enumerate(ngram_sets):
            h = set()
            for gram in grams:
                h.update(self.phrase_index.get(gram, ()))
            if h:
                idx = np.fromiter(h, dtype=np.int64)
                sims[qi, idx] = np.maximum(sims[qi, idx], LEX_SCORE)
            hits.append(h)
        return hits

    # ---------- scoring ----------
    def _component_scores(self, sims: np.ndarray) -> np.ndarray:
        """sims: (Q, N_items) -> (Q, n_people, n_comps) with NaN where a person lacks a component."""
        q = sims.shape[0]
        out = np.full((q, len(self.people), len(COMP_KEYS)), np.nan, dtype=np.float32)
        if not len(self.group_starts):
            return out
        maxes = np.maximum.reduceat(sims, self.group_starts, axis=1)
        out[:, self.group_person, self.group_comp] = maxes
        pub = COMP_KEYS.index("publications")
        for gi in np.flatnonzero(self.group_comp == pub):
            s, e = self.group_starts[gi], self.group_ends[gi]
            block = sims[:, s:e]
            k = min(3, e - s)
            top = -np.partition(-block, k - 1, axis=1)[:, :k]
            out[:, self.group_person[gi], pub] = top.mean(axis=1)
        return out

    def _final(self, comp: np.ndarray) -> np.ndarray:
        w = np.array([COMPONENTS[k][1]() for k in COMP_KEYS], dtype=np.float32)
        have = ~np.isnan(comp)
        num = np.nansum(comp * w, axis=-1)
        den = (have * w).sum(axis=-1)
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(den > 0, num / den, 0.0)

    def evidence(self, sims_row: np.ndarray, person_idx: int, comp_row: np.ndarray, funder: str | None = None,
                 exact: set | None = None, offset: int = 0) -> dict:
        """sims_row holds similarities for items [offset, offset + len): the whole index, or one person's slice."""
        s, e = self.person_range(person_idx)
        idx = np.arange(s, e)
        ev = {}
        for ci, ck in enumerate(COMP_KEYS):
            ids = idx[self.item_comp[idx] == ci]
            if not len(ids):
                continue
            ranked = ids[np.argsort(-sims_row[ids - offset])][:3]
            hits = [{"label": self.item_label[i], "similarity": round(float(sims_row[i - offset]), 3),
                     **({"exact": True} if exact and i in exact else {}),
                     **{k: v for k, v in self.item_extra[i].items() if k in ("url", "pub_id", "kind")}}
                    for i in ranked if sims_row[i - offset] >= config.EVIDENCE_MIN]
            ev[ck] = {"score": None if np.isnan(comp_row[ci]) else round(float(comp_row[ci]), 3), "items": hits}
        if funder:
            same = [self.item_label[i] for i in idx
                    if self.item_extra[i].get("funder") and _same_funder(self.item_extra[i]["funder"], funder)]
            if same:
                ev["same_funder"] = same[:3]
        return ev

    def score_text(self, db: Session, text: str):
        """Rank people for arbitrary text. Returns list of (person_key, score, evidence)."""
        if not self.ready or not len(self.item_vecs):
            return []
        q = self.embed_one(db, text)[None, :]
        sims = q @ self.item_vecs.T
        self._lexical(sims, [ngrams(text)])
        return self._rank(sims, None)[0]

    def _rank(self, sims: np.ndarray, funders: list | None):
        comp = self._component_scores(sims)
        final = self._final(comp)
        results = []
        for qi in range(sims.shape[0]):
            row = []
            for pi in self._order(final[qi], comp[qi]):
                score = float(final[qi, pi])
                if score < config.MATCH_MIN:
                    break
                row.append((pi, score))
            results.append([(self.people[pi], score, (qi, pi)) for pi, score in row])
        self._last = (sims, comp, funders)
        return results

    def match_grants(self, db: Session, grant_ids: list[int] | None = None, person_type: str | None = None):
        """Recompute cached matches for the given grants (all when None). Optionally only one person type."""
        with self._lock:
            if not self.ready:
                self.rebuild(db)
            gidx = {g: i for i, g in enumerate(self.grant_ids)}
            targets = [g for g in (grant_ids or self.grant_ids) if g in gidx]
            if not targets or not len(self.item_vecs):
                return 0
            funders = dict(db.execute(select(Grant.id, Grant.funder).where(Grant.id.in_(targets))).all()) \
                if len(targets) < 900 else dict(db.execute(select(Grant.id, Grant.funder)).all())
            written = 0
            for start in range(0, len(targets), 200):
                chunk = targets[start:start + 200]
                G = self.grant_vecs[[gidx[g] for g in chunk]]
                sims = G @ self.item_vecs.T
                exact = self._lexical(sims, [self.grant_ngrams[gidx[g]] for g in chunk])
                comp = self._component_scores(sims)
                final = self._final(comp)
                # each engine replaces only its own people's matches (internal: faculty/students, external: partners)
                own = [t for t, _ in self.match_types()]
                q = delete(Match).where(Match.grant_id.in_(chunk), Match.person_type.in_(own))
                if person_type:
                    q = q.where(Match.person_type == person_type)
                db.execute(q)
                for qi, gid in enumerate(chunk):
                    for ptype, top_n in self.match_types():
                        if person_type and ptype != person_type:
                            continue
                        cand = [pi for pi in self._order(final[qi], comp[qi]) if self.people[pi][0] == ptype
                                and final[qi, pi] >= config.MATCH_MIN][:top_n]
                        for rank, pi in enumerate(cand, 1):
                            ev = self.evidence(sims[qi], pi, comp[qi, pi], funders.get(gid), exact[qi])
                            db.add(Match(grant_id=gid, person_type=ptype, person_id=self.people[pi][1],
                                         score=round(float(final[qi, pi]), 4), rank=rank, evidence=ev,
                                         computed_at=datetime.utcnow()))
                            written += 1
                db.commit()
            return written

    def grants_for_person(self, db: Session, ptype: str, pid: str, limit: int = 20):
        """Reverse matching: grants that fit one person, with evidence. Computed on the fly."""
        if not self.ready:
            self.rebuild(db)
        pi = self.person_index.get((ptype, pid))
        if pi is None:
            return []
        s, e = self.person_range(pi)
        if s == e or not len(self.grant_vecs):
            return []
        # only this person's items: (grants, items of the person)
        sims = (self.grant_vecs @ self.item_vecs[s:e].T).astype(np.float32)
        phrases = [(pos, self.item_extra[pos]["phrase"]) for pos in range(s, e)
                   if self.item_extra[pos].get("phrase") and lexical_ok(self.item_extra[pos]["phrase"])]
        exact = [set() for _ in self.grant_ids]
        for gi, grams in enumerate(self.grant_ngrams):
            for pos, ph in phrases:
                if ph in grams:
                    sims[gi, pos - s] = max(sims[gi, pos - s], LEX_SCORE)
                    exact[gi].add(pos)
        comps = self.item_comp[s:e]
        comp = np.full((len(self.grant_ids), len(COMP_KEYS)), np.nan, dtype=np.float32)
        pub = COMP_KEYS.index("publications")
        for ci in range(len(COMP_KEYS)):
            cols = np.flatnonzero(comps == ci)
            if not len(cols):
                continue
            block = sims[:, cols]
            if ci == pub:
                k = min(3, len(cols))
                comp[:, ci] = (-np.partition(-block, k - 1, axis=1)[:, :k]).mean(axis=1)
            else:
                comp[:, ci] = block.max(axis=1)
        final = self._final(comp)
        order = np.argsort(-final)
        out = []
        for gi in order:
            if final[gi] < config.MATCH_MIN or len(out) >= limit * 3:
                break
            ev = self.evidence(sims[gi], pi, comp[gi], exact=exact[gi], offset=s)
            out.append((self.grant_ids[gi], float(final[gi]), ev))
        return out

    def rank_text(self, db: Session, text: str, top: int = 10, ptype: str | None = None):
        """Like score_text, with each person's evidence: [(person_key, score, evidence)]."""
        if not self.ready or not len(self.item_vecs):
            return []
        q = self.embed_one(db, text)[None, :]
        sims = (q @ self.item_vecs.T).astype(np.float32)
        exact = self._lexical(sims, [ngrams(text)])[0]
        comp = self._component_scores(sims)
        final = self._final(comp)[0]
        out = []
        for pi in self._order(final, comp[0]):
            if final[pi] < config.MATCH_MIN or len(out) >= top:
                break
            if ptype and self.people[pi][0] != ptype:
                continue
            out.append((self.people[pi], float(final[pi]), self.evidence(sims[0], pi, comp[0, pi], exact=exact)))
        return out

    def rebuild_grants(self, db: Session):
        """Refresh only the grant vectors (after grants were added, edited or hidden)."""
        with self._lock:
            self._build_grants(db)

    def search_grants(self, db: Session, text: str, limit: int = 8):
        if not self.ready or not len(self.grant_vecs):
            return []
        q = self.embed_one(db, text)
        sims = self.grant_vecs @ q
        order = np.argsort(-sims)[:limit * 4]
        return [(self.grant_ids[i], float(sims[i])) for i in order]

    def search_items(self, db: Session, text: str, limit: int = 10):
        """Evidence items (publications, interests...) most similar to text."""
        if not self.ready or not len(self.item_vecs):
            return []
        q = self.embed_one(db, text)
        sims = self.item_vecs @ q
        order = np.argsort(-sims)[:limit]
        return [(self.people[self.item_person[i]], COMP_KEYS[self.item_comp[i]], self.item_label[i], float(sims[i]))
                for i in order]

    def person_vectors(self):
        """Mean evidence vector per person (for AI-suggested clusters)."""
        vecs = np.zeros((len(self.people), self.item_vecs.shape[1]), dtype=np.float32)
        counts = np.bincount(self.item_person, minlength=len(self.people)).astype(np.float32)
        np.add.at(vecs, self.item_person, self.item_vecs)
        vecs /= np.maximum(counts, 1)[:, None]
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        return vecs / np.maximum(norms, 1e-6)


class PartnerEngine(Engine):
    """External matches: staff of AURAK's partner universities, scored exactly like AURAK people.

    Evidence per person: stated research interests, OpenAlex topics, keywords, the most recent publications
    (config.PARTNER_PUBS_PER_PERSON) and past grants/projects. The built index is cached on disk
    (data/partner_index.*) and reused while the partner data is unchanged.
    """
    kind = "external"
    CACHE_VERSION = 1

    def match_types(self):
        return (("partner", config.MATCH_TOP_PARTNERS),)

    def _order(self, final: np.ndarray, comp: np.ndarray) -> np.ndarray:
        """Same scores; exact ties (common when a profile has a single interest phrase printed in the text) go to
        the person with more matching evidence across components."""
        breadth = np.nan_to_num(comp, nan=0.0).sum(axis=-1)
        return np.lexsort((-breadth, -np.round(final, 4)))

    def _signature(self, db: Session) -> str:
        from sqlalchemy import func
        parts = [db.scalar(select(func.count()).select_from(PartnerFaculty).where(PartnerFaculty.visible == true())),
                 db.scalar(select(func.count()).select_from(PartnerPublication)),
                 db.scalar(select(func.count()).select_from(PartnerProject)),
                 db.scalar(select(func.max(PartnerUniversity.imported_at))),
                 config.EMBEDDING_MODEL, config.PARTNER_PUBS_PER_PERSON, self.CACHE_VERSION]
        return sha("|".join(str(p) for p in parts))

    def _cache_paths(self):
        return config.DATA_DIR / "partner_index.npz", config.DATA_DIR / "partner_index.json"

    def _load_cache(self, signature: str) -> bool:
        import json
        npz, meta_p = self._cache_paths()
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            if meta.get("signature") != signature:
                return False
            arr = np.load(npz)
            people = [tuple(p) for p in meta["people"]]
            self._set_index(people, {tuple(p): m for p, m in zip(meta["people"], meta["people_meta"])},
                            arr["vecs"], arr["person"], arr["comp"], meta["labels"], meta["extras"])
            return True
        except (OSError, ValueError, KeyError):
            return False

    def _save_cache(self, signature: str):
        import json
        npz, meta_p = self._cache_paths()
        np.savez(npz, vecs=self.item_vecs, person=self.item_person, comp=self.item_comp)
        meta_p.write_text(json.dumps({"signature": signature, "people": [list(p) for p in self.people],
                                      "people_meta": [self.people_meta[p] for p in self.people],
                                      "labels": self.item_label, "extras": self.item_extra}), encoding="utf-8")

    def _build_people(self, db: Session):
        signature = self._signature(db)
        if self._load_cache(signature):
            log.info("external index: loaded %d people from cache", len(self.people))
            return
        unis = {u.key: u for u in db.scalars(select(PartnerUniversity))}
        pubs = defaultdict(list)
        q = select(PartnerPublication.faculty_id, PartnerPublication.id, PartnerPublication.title,
                   PartnerPublication.abstract, PartnerPublication.year, PartnerPublication.url,
                   PartnerPublication.doi)
        for row in db.execute(q):
            pubs[row.faculty_id].append(row)
        projects = defaultdict(list)
        for p in db.scalars(select(PartnerProject)):
            projects[p.faculty_id].append(p)

        items, people, meta = [], [], {}
        visible_unis = {k for k, u in unis.items() if u.visible}
        for f in db.scalars(select(PartnerFaculty).where(PartnerFaculty.visible == true()).order_by(PartnerFaculty.id)):
            if f.partner_key not in visible_unis:
                continue
            mine = []
            seen = set()
            for t in f.research_interests or []:
                for frag in split_phrases(t):
                    n = norm_text(frag)
                    if n and n not in seen:
                        seen.add(n)
                        mine.append(("interests", frag, frag, {"phrase": n}))
            for t in (f.openalex_topics or [])[:15]:
                mine.append(("topics", t, t, {"phrase": norm_text(t)}))
            for raw in (f.research_keywords or [])[:25]:
                for k in split_phrases(raw):
                    n = norm_text(k)
                    if n and n not in seen:
                        seen.add(n)
                        mine.append(("keywords", k, k, {"phrase": n}))
            recent = sorted(pubs.get(f.id, []), key=lambda r: (-(r.year or 0), r.id))[:config.PARTNER_PUBS_PER_PERSON]
            for r in recent:
                text = r.title + (". " + r.abstract[:500] if r.abstract else "")
                url = r.url or (f"https://doi.org/{r.doi}" if r.doi else None)
                mine.append(("publications", text, r.title + (f" ({r.year})" if r.year else ""),
                             {"pub_id": r.id, "url": url}))
            for p in projects.get(f.id, [])[:15]:
                text = f"{p.title}. {p.funder or ''}. {(p.description or '')[:300]}"
                label = (f"{p.title}" + (f" — {p.funder}" if p.funder else "")) if p.kind == "grant" else f"Project: {p.title}"
                mine.append(("past_grants", text, label, {"funder": p.funder, "kind": p.kind}))
            if not mine:
                continue  # nothing to match on (no interests, keywords, topics, papers or projects published)
            people.append(("partner", f.id))
            u = unis.get(f.partner_key)
            meta[("partner", f.id)] = {"name": f.full_name, "school": f.school, "department": f.department,
                                       "partner_key": f.partner_key, "university": u.name if u else f.partner_key,
                                       "country": u.country if u else None}
            idx = len(people) - 1
            items += [(idx, c, t, lbl, ex) for c, t, lbl, ex in mine]

        vecs = self.embed(db, [t for _, _, t, _, _ in items])
        order = sorted(range(len(items)), key=lambda i: (items[i][0], COMP_KEYS.index(items[i][1])))
        self._set_index(people, meta,
                        vecs[order] if len(order) else np.zeros((0, 384), dtype=np.float32),
                        np.array([items[i][0] for i in order], dtype=np.int32),
                        np.array([COMP_KEYS.index(items[i][1]) for i in order], dtype=np.int8),
                        [items[i][3] for i in order], [items[i][4] for i in order])
        if people:
            self._save_cache(signature)


def _same_funder(a: str, b: str) -> bool:
    a, b = set(norm_text(a).split()) - {"the", "for", "of", "and"}, set(norm_text(b).split()) - {"the", "for", "of", "and"}
    return bool(a and b) and len(a & b) / min(len(a), len(b)) >= 0.6


engine = Engine()                  # internal matches: AURAK faculty and students
partner_engine = PartnerEngine()   # external matches: partner-university staff


def label(score: float) -> str:
    if score >= config.MATCH_STRONG:
        return "Strong match"
    return "Possible match"
