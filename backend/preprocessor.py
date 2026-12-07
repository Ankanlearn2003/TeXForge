import hashlib
import re
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import List

from fastapi import HTTPException, UploadFile

MAX_UPLOAD_BYTES = 100 * 1024 * 1024      # 100 MB upload cap
MAX_EXTRACTED_BYTES = 250 * 1024 * 1024   # 250 MB extracted cap
IMAGE_MAX_DIM = 1800                      # Low-RAM print-safe cap
IMAGE_MIN_BYTES = 250 * 1024              # Only optimize images > 250 KB


class ConversionError(Exception):
    def __init__(self, stage: str, summary: str, log: str, status_code: int = 422):
        self.stage = stage
        self.summary = summary
        self.log = log
        self.status_code = status_code


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return cleaned or "output"


def create_workspace() -> Path:
    return Path(tempfile.mkdtemp(prefix="texforge_"))


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    extracted_total = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                mode = member.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise HTTPException(status_code=400, detail="Symlinks in ZIP archives are blocked.")

                extracted_total += member.file_size
                if extracted_total > MAX_EXTRACTED_BYTES:
                    raise HTTPException(status_code=413, detail="Extracted ZIP size exceeds 250 MB limit.")

                target = (dest_dir / member.filename).resolve()
                if not target.is_relative_to(dest_resolved):
                    raise HTTPException(status_code=400, detail="Unsafe path detected inside ZIP.")

            zf.extractall(dest_dir)
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="Uploaded ZIP file is invalid or corrupted.")


async def prepare_workspace(
    workdir: Path,
    files: List[UploadFile] | None,
    raw_latex: str | None,
) -> None:
    if raw_latex and raw_latex.strip():
        encoded = raw_latex.encode("utf-8")
        if len(encoded) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="LaTeX input exceeds size limit.")
        (workdir / "document.tex").write_bytes(encoded)
        return

    if not files:
        raise HTTPException(status_code=400, detail="Upload at least one file or provide LaTeX code.")

    total_bytes = 0
    for upload in files:
        if not upload.filename:
            continue
        safe_name = Path(upload.filename).name
        dest = workdir / safe_name

        with dest.open("wb") as out:
            while chunk := await upload.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Upload exceeds 100 MB limit.")
                out.write(chunk)

        if safe_name.lower().endswith(".zip"):
            safe_extract_zip(dest, workdir)
            dest.unlink()


def find_main_tex(workdir: Path, requested_main: str | None = None) -> Path:
    tex_files = sorted(
        (
            f for f in workdir.rglob("*.tex")
            if "__MACOSX" not in f.parts and not f.name.startswith("._")
        ),
        key=lambda f: (len(f.relative_to(workdir).parts), f.name.lower() != "main.tex", f.as_posix()),
    )
    if not tex_files:
        raise HTTPException(status_code=400, detail="No .tex files found in the uploaded project.")

    if requested_main and requested_main.strip():
        target = requested_main.strip()
        for f in tex_files:
            if f.name == target or f.relative_to(workdir).as_posix() == target:
                return f
        raise HTTPException(status_code=400, detail=f"Requested main file '{target}' was not found.")

    docclass_re = re.compile(r"^\s*\\documentclass(?:\[[^\]]*\])?\{([^}]+)\}", re.MULTILINE)
    secondary_candidate = None

    for f in tex_files:
        content = f.read_text(encoding="utf-8", errors="ignore")
        match = docclass_re.search(content)
        if match:
            cls_name = match.group(1).strip().lower()
            if cls_name not in {"subfiles", "standalone"}:
                return f
            secondary_candidate = secondary_candidate or f

    return secondary_candidate or tex_files[0]


def detect_compiler(main_tex: Path, requested: str) -> str:
    if requested != "auto":
        return requested

    sample = main_tex.read_text(encoding="utf-8", errors="ignore")
    active_lines = "\n".join(
        line for line in sample.splitlines() if not line.lstrip().startswith("%")
    )

    if re.search(r"\\usepackage(?:\[[^\]]*\])?\{[^}]*\b(luacode|luatexbase|luamplib)\b", active_lines):
        return "lualatex"
    if re.search(r"\\usepackage(?:\[[^\]]*\])?\{[^}]*\b(fontspec|polyglossia|unicode-math|xeCJK)\b", active_lines):
        return "xelatex"
    return "pdflatex"


def _optimize_images_in_process(workdir: Path) -> int:
    from PIL import Image

    saved_bytes = 0
    for path in workdir.rglob("*"):
        if not path.is_file() or "__MACOSX" in path.parts:
            continue
        ext = path.suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg"}:
            continue
        orig_size = path.stat().st_size
        if orig_size < IMAGE_MIN_BYTES:
            continue

        tmp_out = path.with_name(f".opt_{path.name}")
        try:
            with Image.open(path) as img:
                w, h = img.size
                resized = False
                if max(w, h) > IMAGE_MAX_DIM:
                    img.thumbnail((IMAGE_MAX_DIM, IMAGE_MAX_DIM), Image.Resampling.LANCZOS)
                    resized = True

                if ext in {".jpg", ".jpeg"}:
                    if img.mode not in ("RGB", "L"):
                        img = img.convert("RGB")
                    img.save(tmp_out, format="JPEG", quality=85, optimize=True)
                else:
                    if not resized and orig_size < 750 * 1024:
                        continue
                    img.save(tmp_out, format="PNG", optimize=True, compress_level=6)

            new_size = tmp_out.stat().st_size
            if 0 < new_size < orig_size:
                tmp_out.replace(path)
                saved_bytes += orig_size - new_size
            else:
                tmp_out.unlink(missing_ok=True)
        except Exception:
            tmp_out.unlink(missing_ok=True)

    return saved_bytes


def optimize_project_images(workdir: Path) -> int:
    """Run Pillow in a short-lived subprocess so 100% of RAM is freed before pdflatex runs."""
    subprocess.run(
        [sys.executable, "-m", "backend.preprocessor", "--optimize", str(workdir)],
        check=False,
        timeout=180,
    )
    return 0


def compute_build_key(
    workdir: Path,
    output_format: str,
    compiler: str,
    optimize_images: bool,
    main_tex: Path,
) -> str:
    hasher = hashlib.sha256()
    hasher.update(
        f"{output_format}|{compiler}|{optimize_images}|{main_tex.relative_to(workdir).as_posix()}".encode()
    )

    for path in sorted(workdir.rglob("*")):
        if path.is_file() and "__MACOSX" not in path.parts:
            hasher.update(path.relative_to(workdir).as_posix().encode())
            with path.open("rb") as fh:
                while chunk := fh.read(65536):
                    hasher.update(chunk)

    return hasher.hexdigest()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--optimize":
        _optimize_images_in_process(Path(sys.argv[2]))
