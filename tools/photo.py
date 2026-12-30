#!/usr/bin/env python3
"""The candidate's profile photo: one processed JPEG at documents/cv/photo.jpg, used on the CV and in form upload fields.
    python -m tools photo import ~/Downloads/me.jpg   # fit it inside 900x1200 px (keeps the ratio), upright, JPEG, no metadata
    python -m tools photo                             # print the photo path and size
The CV shows the photo unless AI_JOB_SEARCH_CV_PHOTO=off or the job's location is in the US, Canada, UK, Ireland, Australia or New Zealand; a form with a photo upload field gets it either way.
"""
from __future__ import annotations
import argparse
import sys
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
from tools.paths import PHOTO_FILE  # noqa: E402
from tools.settings import settings  # noqa: E402

MAX_SIZE = (900, 1200)
NO_PHOTO_REGIONS = {"US", "CA", "UK", "GB", "IE", "AU", "NZ"}  # where a photo on a CV is discouraged (equal-opportunity norms)
JPEG_QUALITY = 88


def import_photo(source: Path, dest: Path = PHOTO_FILE) -> Path:
    """Write `source` to `dest` as an upright RGB JPEG of at most MAX_SIZE, without EXIF (location, device)."""
    from PIL import Image, ImageOps
    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
    image.thumbnail(MAX_SIZE, Image.Resampling.LANCZOS)
    dest.parent.mkdir(parents=True, exist_ok=True)
    image.save(dest, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return dest


def form_photo(path: Path = PHOTO_FILE) -> Optional[str]:
    """The photo for a form's upload field, or None when none was imported."""
    return str(path) if path.is_file() else None


def cv_photo(path: Path = PHOTO_FILE, location: str = "") -> Optional[Path]:
    """The photo to print on the CV, or None when there is none, AI_JOB_SEARCH_CV_PHOTO is off, or the job's location is in
    a country where CVs go without one (NO_PHOTO_REGIONS). A location that names no country keeps the photo."""
    if not (path.is_file() and settings().cv_photo):
        return None
    from tools.preferences import regions_in
    return None if regions_in(location or "") & NO_PHOTO_REGIONS else path


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Profile photo for the CV and application forms")
    sub = parser.add_subparsers(dest="action")
    sub.add_parser("show", help="print the current photo path (default)")
    imp = sub.add_parser("import", help="process an image and make it the profile photo")
    imp.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    if args.action == "import":
        if not args.file.is_file():
            print(f"No such file: {args.file}", file=sys.stderr)
            return 2
        dest = import_photo(args.file)
        print(f"{dest} ({dest.stat().st_size // 1024} KB)")
        return 0
    current = form_photo()
    print(f"{current} ({Path(current).stat().st_size // 1024} KB)" if current else "No photo yet: python -m tools photo import <file>")
    return 0 if current else 1


if __name__ == "__main__":
    sys.exit(main())
