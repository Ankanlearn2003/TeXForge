import asyncio
import gc
import os
import signal
import zipfile
from pathlib import Path
from typing import Callable

from .pdf_worker import compile_to_pdf
from .preprocessor import ConversionError


def _collect_resource_paths(project_root: Path) -> str:
    dirs = [str(project_root)]
    for path in sorted(project_root.rglob("*")):
        if path.is_dir() and "__MACOSX" not in path.parts:
            dirs.append(str(path))
    return os.pathsep.join(dirs)


async def convert_with_pandoc(main_tex: Path, timeout: int = 180) -> tuple[Path, str]:
    project_root = main_tex.parent
    out_docx = project_root / f"{main_tex.stem}.docx"

    cmd = [
        "pandoc",
        main_tex.name,
        "--standalone",
        "-o",
        out_docx.name,
        f"--resource-path={_collect_resource_paths(project_root)}",
    ]

    bib_files = sorted(project_root.rglob("*.bib"))
    if bib_files:
        rel_bib = bib_files[0].relative_to(project_root).as_posix()
        cmd.extend([f"--bibliography={rel_bib}", "--citeproc"])
        csl_files = sorted(project_root.rglob("*.csl"))
        if csl_files:
            rel_csl = csl_files[0].relative_to(project_root).as_posix()
            cmd.append(f"--csl={rel_csl}")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(project_root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        raise ConversionError(
            stage="pandoc",
            summary=f"Word conversion timed out after {timeout}s.",
            log="Pandoc exceeded the allowed execution time.",
            status_code=408,
        )

    combined = stdout.decode("utf-8", "ignore") + "\n" + stderr.decode("utf-8", "ignore")
    if proc.returncode != 0 or not out_docx.exists():
        raise ConversionError(
            stage="pandoc",
            summary="Pandoc could not parse custom LaTeX macros. Try 'Word — Exact Layout' mode.",
            log=combined[-8000:],
        )

    return out_docx, combined[-8000:]


def _pdf_to_docx_sync(pdf_path: Path, docx_path: Path) -> None:
    from pdf2docx import Converter

    cv = Converter(str(pdf_path))
    try:
        cv.convert(str(docx_path))
    finally:
        cv.close()
        gc.collect()


async def convert_via_pdf_layout(
    main_tex: Path,
    compiler: str = "pdflatex",
    timeout: int = 600,
    on_stage: Callable[[str], None] | None = None,
) -> tuple[Path, str, str]:
    pdf_res = await compile_to_pdf(
        main_tex, compiler=compiler, timeout=timeout, on_stage=on_stage
    )
    out_docx = pdf_res.pdf_path.with_suffix(".docx")

    if on_stage:
        on_stage("Converting rendered PDF pages to Word layout...")

    try:
        await asyncio.wait_for(
            asyncio.to_thread(_pdf_to_docx_sync, pdf_res.pdf_path, out_docx),
            timeout=300,
        )
    except asyncio.TimeoutError:
        raise ConversionError(
            stage="pdf2docx",
            summary="PDF-to-Word layout conversion timed out.",
            log="The generated PDF was too complex to convert within the time limit.",
            status_code=408,
        )
    except Exception as exc:
        raise ConversionError(
            stage="pdf2docx",
            summary="PDF-to-Word layout conversion failed.",
            log=str(exc),
        )

    return out_docx, pdf_res.warning, pdf_res.log


async def compile_both_bundle(
    main_tex: Path,
    compiler: str = "pdflatex",
    on_stage: Callable[[str], None] | None = None,
) -> tuple[Path, str, str]:
    pdf_res = await compile_to_pdf(
        main_tex, compiler=compiler, timeout=600, on_stage=on_stage
    )

    if on_stage:
        on_stage("Generating companion Word document...")

    try:
        docx_path, _ = await convert_with_pandoc(main_tex)
    except ConversionError:
        if on_stage:
            on_stage("Pandoc skipped custom macros — falling back to Exact Layout Word...")
        docx_path = pdf_res.pdf_path.with_suffix(".docx")
        await asyncio.to_thread(_pdf_to_docx_sync, pdf_res.pdf_path, docx_path)

    bundle_path = main_tex.parent / f"{main_tex.stem}_bundle.zip"
    with zipfile.ZipFile(bundle_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(pdf_res.pdf_path, arcname=pdf_res.pdf_path.name)
        zf.write(docx_path, arcname=docx_path.name)

    return bundle_path, pdf_res.warning, pdf_res.log
