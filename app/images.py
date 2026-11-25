"""Photos from aurak.ac.ae used on the dashboard's cards, the logo and faculty photos.

Every image was taken from the AURAK page on the same topic (department, programme or research centre page).
aurak.ac.ae now answers requests from other sites with a bot check, so its images no longer load when embedded.
A copy of any aurak.ac.ae image placed in app/static/aurak-media/ (same file name as on aurak.ac.ae) is served
from the dashboard instead; images without a copy keep the original link (faculty without one show initials).
"""
import os
from urllib.parse import urlparse

from app.config import ROOT

MEDIA = "https://aurak.ac.ae/storage/media/"
LOGO = "https://aurak.ac.ae/storage/assets/images/american-university-uae.webp"
LOCAL_DIR = ROOT / "app" / "static" / "aurak-media"
LOCAL_URL = "/static/aurak-media/"
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg")


def local_files() -> set[str]:
    try:
        return {n for n in os.listdir(LOCAL_DIR) if n.lower().endswith(IMAGE_EXT)}
    except OSError:
        return set()


def media(url: str | None, files: set[str] | None = None) -> str | None:
    """The local copy of an aurak.ac.ae image when there is one, else the original link."""
    if not url:
        return url
    u = urlparse(url)
    if not (u.netloc == "aurak.ac.ae" or u.netloc.endswith(".aurak.ac.ae")):
        return url
    name = u.path.rsplit("/", 1)[-1]
    have = local_files() if files is None else files
    return LOCAL_URL + name if name in have else url


class MediaDict(dict):
    """A dict of image links that hands out local copies when they exist (used by the templates)."""

    def __getitem__(self, key):
        return media(super().__getitem__(key))

    def get(self, key, default=None):
        return media(super().get(key, default))

    def items(self):
        files = local_files()
        return [(k, media(v, files)) for k, v in super().items()]

    def values(self):
        return [v for _, v in self.items()]

    def resolved(self) -> dict:
        return dict(self.items())

# One photo per research cluster (key from app/clusters.py)
CLUSTER_IMAGES = MediaDict({
    "ai-data": MEDIA + "artifical-intelligence.jpg",                   # BS in Artificial Intelligence
    "cyber-networks": MEDIA + "cyber-security-1.jpg",                   # Computer Science & Engineering
    "energy-environment": MEDIA + "master-of-sustaibalef.jpg",          # MSc Sustainable and Renewable Energy
    "smart-cities": MEDIA + "bachelor-of-architecture-banner.jpg",      # Architecture and Civil Engineering
    "robotics-systems": MEDIA + "bseee-robotics.jpg",                   # Mechanical, Electrical & Intelligent Systems
    "chem-materials": MEDIA + "chemical-2.jpg",                         # Chemical and Petroleum Engineering
    "health-biotech": MEDIA + "biotechnology-2.jpg",                    # Biotechnology
    "math-physics": MEDIA + "department-of-mathematics-and-natural-sciencesf.jpg",  # Mathematics and Physics
    "business-economy": MEDIA + "bsba-business-analytics.jpg",          # Business Analytics
    "society-education": MEDIA + "dept-of-humanties-1.jpg",             # Humanities and Social Sciences
})

# Home page tiles and hero
PAGE_IMAGES = MediaDict({
    "hero": MEDIA + "campus.jpg",
    "uae": MEDIA + "rakric-bannerf.jpg",                     # RAK Research & Innovation Center
    "international": MEDIA + "international-student-program.jpg",
    "closing": MEDIA + "research-and-innovation.jpg",
})

# Rotating pool for grant tiles (news / events lists); picked by grant id so a grant keeps its photo
GRANT_POOL = [
    MEDIA + "soec.jpg", MEDIA + "ataic.jpg", MEDIA + "research-and-innovation.jpg", MEDIA + "campus.jpg",
    MEDIA + "sustainability-6.jpg", MEDIA + "rakric-bannerf.jpg", MEDIA + "bscivil.jpg",
    MEDIA + "biotechnology-2.jpg", MEDIA + "artifical-intelligence.jpg",
]

# aurak.ac.ae/robots.txt asks that these files not be used (checked 26 Oct 2026); the dashboard shows initials instead.
DISALLOWED_PATHS = {
    "/storage/media/lobna-nassar.jpg", "/storage/media/lobna-nassar-600w.jpg",
    "/storage/media/lobna-nassar-1200w.jpg", "/storage/media/lobna-nassar-1.jpg",
    # AURAK's own "no photo" silhouettes: show initials instead
    "/storage/media/profile-dummy-1.jpg", "/storage/media/profile-dummy-5.jpg",
}


def grant_image(grant_id: int) -> str:
    return media(GRANT_POOL[(grant_id or 0) % len(GRANT_POOL)])


def image_allowed(url: str | None) -> bool:
    return bool(url) and urlparse(url).path not in DISALLOWED_PATHS
