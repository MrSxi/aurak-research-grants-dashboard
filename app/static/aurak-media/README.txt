AURAK images served by the dashboard itself
============================================

aurak.ac.ae now answers requests from other websites with a bot check (SiteGround captcha), so its
images (faculty photos, logo, cluster and home page pictures) no longer load inside the dashboard.

Put a copy of each image in this folder, with the same file name it has on aurak.ac.ae.
files-needed.csv lists every file name, what it is used for and its original link.
The dashboard picks a copy up automatically (no restart needed). Images without a copy keep the original
link, and faculty without a photo show their initials.

The photos are not stored in git (they are people's photos); only this note and the list are.
