#!/usr/bin/env python3
"""One PDF with every certificate in documents/diplomas/ (index.yaml lists them), for "Upload certificates" form fields.
    python tools/certificates.py            # build (or reuse) documents/diplomas/<Name>_Certificates.pdf and print its path
Images are placed one per page with Typst (already used for the CV); PDFs are appended with pypdf. The bundle is rebuilt
only when a certificate file or index.yaml changes (tools/checkpoint.memo keyed by their sizes and modification times).
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.paths import DIPLOMAS_DIR  # noqa: E402
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}


def certificate_files(folder: Path = DIPLOMAS_DIR) -> List[Path]:
    """The certificate files in index.yaml order (files not listed there follow, sorted)."""
    from tools.config_loader import read_yaml
    index = folder / "index.yaml"
    listed: List[Path] = []
    if index.is_file():
        for item in read_yaml(index).get("certificates", []):
            path = folder / str(item.get("file", ""))
            if path.is_file():
                listed.append(path)
    rest = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES | {".pdf"} and p not in listed
                  and not p.name.endswith("_Certificates.pdf")) if folder.is_dir() else []
    return listed + rest


def _images_pdf(images: List[Path], out: Path) -> None:
    typst = shutil.which("typst")
    if not typst:
        raise RuntimeError("typst is not installed")
    with tempfile.TemporaryDirectory() as tmp:
        pages = []
        for i, img in enumerate(images):
            local = Path(tmp) / f"img{i}{img.suffix.lower()}"
            shutil.copyfile(img, local)
            pages.append(f'#align(center + horizon)[#image("{local.name}", width: 100%)]')
        source = Path(tmp) / "certs.typ"
        source.write_text('#set page(paper: "a4", flipped: true, margin: 1cm)\n' + "\n#pagebreak()\n".join(pages) + "\n", encoding="utf-8")
        subprocess.run([typst, "compile", str(source), str(out)], check=True, capture_output=True)


def build_bundle(owner: str, folder: Path = DIPLOMAS_DIR) -> Optional[Path]:
    """Build documents/diplomas/<Owner>_Certificates.pdf; None when there are no certificates."""
    from pypdf import PdfReader, PdfWriter
    files = certificate_files(folder)
    if not files:
        return None
    out = folder / f"{owner}_Certificates.pdf"
    writer = PdfWriter()
    with tempfile.TemporaryDirectory() as tmp:
        batch: List[Path] = []

        def flush() -> None:
            if batch:
                part = Path(tmp) / f"part{len(writer.pages)}.pdf"
                _images_pdf(batch, part)
                for page in PdfReader(str(part)).pages:
                    writer.add_page(page)
                batch.clear()

        for path in files:
            if path.suffix.lower() in IMAGE_SUFFIXES:
                batch.append(path)
                continue
            flush()
            for page in PdfReader(str(path)).pages:
                writer.add_page(page)
        flush()
    with out.open("wb") as handle:
        writer.write(handle)
    return out


def certificates_pdf(owner: str, folder: Path = DIPLOMAS_DIR) -> Optional[str]:
    """Path of the certificates bundle, rebuilt only when the inputs changed; None when there is nothing to send."""
    from tools.checkpoint import memo
    files = certificate_files(folder)
    if not files:
        return None
    index = folder / "index.yaml"
    fingerprint = [[p.name, p.stat().st_size, int(p.stat().st_mtime)] for p in files + ([index] if index.is_file() else [])]
    out = folder / f"{owner}_Certificates.pdf"
    key = f"{owner}:{fingerprint}"
    path = memo("certificates_bundle", key, lambda: str(build_bundle(owner, folder) or ""))
    if not path or not Path(path).is_file():
        path = str(build_bundle(owner, folder) or "")
    return path or (str(out) if out.is_file() else None)


def main() -> int:
    from tools.profile_manager import DEFAULT_PROFILE_FILE, load_profile
    owner = load_profile(DEFAULT_PROFILE_FILE).identity.name.replace(" ", "_")
    path = certificates_pdf(owner)
    print(path or "no certificates in documents/diplomas/")
    return 0 if path else 1


if __name__ == "__main__":
    sys.exit(main())
