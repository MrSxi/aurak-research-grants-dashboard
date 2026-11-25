"""Import the partner-university datasets and compute external matches.

Usage (from the project folder):
    .venv-local\\Scripts\\python scripts\\import_partners.py                # import, check photos, index, match
    .venv-local\\Scripts\\python scripts\\import_partners.py --skip-photos  # no web requests for photos
    .venv-local\\Scripts\\python scripts\\import_partners.py --folder "path\\to\\ALL_INSTITUTIONS_DATA"
The data folder holds one dataset per university (see app/partners.py for the accepted layouts). Re-running
replaces each university's rows with the current files. The first run embeds ~150,000 evidence items, which
takes a while on a laptop; later runs reuse the stored vectors.
"""
import argparse
import logging
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.db import SessionLocal, init_db  # noqa: E402
from app.partner_photos import apply_photos, check_photos  # noqa: E402
from app.partners import import_partners  # noqa: E402
from app.services.matching import partner_engine  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder", default=None)
    ap.add_argument("--skip-photos", action="store_true", help="only re-apply earlier photo checks (no web requests)")
    ap.add_argument("--skip-match", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    for noisy in ("httpx", "sentence_transformers"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    init_db()
    db = SessionLocal()
    t = time.time()
    counts = import_partners(db, pathlib.Path(args.folder) if args.folder else None)
    print(f"Imported {len(counts)} partner universities:",
          {k: sum(v[k] for v in counts.values()) for k in ("faculty", "publications", "projects")})
    print("Photos:", apply_photos(db) if args.skip_photos else check_photos(db))
    if not args.skip_match:
        partner_engine.rebuild(db)
        print(f"External matches written: {partner_engine.match_grants(db)}")
    db.close()
    print(f"Done in {time.time() - t:.0f} s")


if __name__ == "__main__":
    main()
