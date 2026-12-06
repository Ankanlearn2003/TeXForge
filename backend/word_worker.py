import asyncio
import zipfile
from pathlib import Path

from pdf2docx import Converter

from .pdf_worker import CompilerType, compile_to_pdf
from .preprocessor import ConversionError


async def convert_with_pandoc(main_tex: Path, timeout: int = 180) -> Path:
    project_root = main_tex.parent
    out_docx = project_root / f"{main_tex.stem}.docx"

    cmd = [
        "pandoc",
        main_tex.name,
        "-o",
        out_docx.name,
        f"--resource-path={project_root}",
    ]

    bib_files = sorted(project_root.rglob("*.bib"))
    if bib_files:
        rel_bib = bib_files[0].relative_to(project_root).as_posix()
        cmd.extend([f"--bibliography={rel_bib}", "--citeproc"])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(project_root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ConversionError(
            stage="pandoc",
            summary=f"Word conversion timed out after {timeout}s.",
            log="Pandoc exceeded the allowed execution time.",
            status_code=408,
        )

    if proc.returncode != 0 or not out_docx.exists():
        combined = stdout.decode("utf-8", "ignore") + "\n" + stderr.decode("utf-8", "ignore")
        raise ConversionError(
            stage="pandoc",
            summary="Pandoc could not parse custom LaTeX macros. Try 'Word — Exact Layout' mode.",
            log=combined[-6000:],
        )

    return out_docx


def _pdf_to_docx_sync(pdf_path: Path, docx_path: Path) -> None:
    cv = Converter(str(pdf_path))
    try:
        cv.convert(str(docx_path))
    finally:
        cv.close()


async def convert_via_pdf_layout(
    main_tex: Path,
    compiler: CompilerType = "pdflatex",
    timeout: int = 300,
) -> tuple[Path, str]:
    pdf_res = await compile_to_pdf(main_tex, compiler=compiler, timeout=timeout)
    out_docx = pdf_res.pdf_path.with_suffix(".docx")

    try:
        await asyncio.wait_for(
            asyncio.to_thread(_pdf_to_docx_sync, pdf_res.pdf_path, out_docx),
            timeout=timeout,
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

    return out_docx, pdf_res.warning


async def compile_both_bundle(
    main_tex: Path,
    compiler: CompilerType = "pdflatex",
) -> tuple[Path, str]:
    pdf_res = await compile_to_pdf(main_tex, compiler=compiler, timeout=300)

    try:
        docx_path = await convert_with_pandoc(main_tex)
    except ConversionError:
        docx_path = pdf_res.pdf_path.with_suffix(".docx")
        await asyncio.to_thread(_pdf_to_docx_sync, pdf_res.pdf_path, docx_path)

    bundle_path = main_tex.parent / f"{main_tex.stem}_bundle.zip"
    with zipfile.ZipFile(bundle_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(pdf_res.pdf_path, arcname=pdf_res.pdf_path.name)
        zf.write(docx_path, arcname=docx_path.name)

    return bundle_path, pdf_res.warning
