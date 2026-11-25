"""Copy saved aurak.ac.ae images into the dashboard (app/static/aurak-media).

aurak.ac.ae blocks images embedded in other sites, so the dashboard serves its own copies. To collect them:
  1. In your own browser, open the aurak.ac.ae pages that show the photos (each school's faculty page, the
     research clusters' department pages, the home page) and save each with "Save page as > Webpage, Complete".
     Or save single images with right-click > "Save image as".
  2. Run:  .venv-local\\Scripts\\python scripts\\collect_aurak_images.py "C:\\Users\\<you>\\Downloads"
The script looks through that folder (and its subfolders) for the file names listed in
app/static/aurak-media/files-needed.csv, copies the ones it finds, and lists what is still missing.
"""
import csv
import pathlib
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEST = ROOT / "app" / "static" / "aurak-media"
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    src = pathlib.Path(sys.argv[1])
    with open(DEST / "files-needed.csv", encoding="utf-8-sig") as f:
        needed = {r["file name to save here"]: r["used for"] for r in csv.DictReader(f)}
    # browsers sometimes add " (1)" or change the case; match on the plain lower-case name
    found = {}
    for p in src.rglob("*"):
        if not p.is_file():
            continue
        name = p.name.lower().replace(" (1)", "").replace(" (2)", "")
        for want in needed:
            if name == want.lower() and want not in found:
                with open(p, "rb") as fh:
                    if fh.read(8).startswith(IMAGE_MAGIC):  # a real image, not a saved error page
                        found[want] = p
    for want, p in found.items():
        shutil.copyfile(p, DEST / want)
    missing = [f"{n}  ({u})" for n, u in needed.items() if not (DEST / n).exists()]
    print(f"Copied {len(found)} images. {len(needed) - len(missing)} of {len(needed)} are now in place.")
    if missing:
        print("Still missing:")
        print("\n".join("  " + m for m in missing))


if __name__ == "__main__":
    main()
