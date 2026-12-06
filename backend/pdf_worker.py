import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .preprocessor import ConversionError

CompilerType = Literal["pdflatex", "xelatex", "lualatex"]

ENGINE_FLAGS = {
    "pdflatex": "-pdf",
    "xelatex": "-xelatex",
    "lualatex": "-lualatex",
}


@dataclass
class PdfBuildResult:
    pdf_path: Path
    warning: str = ""
    log: str = ""


def extract_latex_error(log_text: str) -> str:
    lines = log_text.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("!"):
            snippet = lines[idx : idx + 2]
            return " | ".join(s.strip() for s in snippet if s.strip())[:350]
    return "Compiled with LaTeX warnings or non-fatal errors."


async def compile_to_pdf(
    main_tex: Path,
    compiler: CompilerType = "pdflatex",
    timeout: int = 300,
) -> PdfBuildResult:
    project_root = main_tex.parent
    out_pdf = project_root / f"{main_tex.stem}.pdf"

    cmd = [
        "latexmk",
        ENGINE_FLAGS[compiler],
        "-f",
        "-interaction=nonstopmode",
        "-no-shell-escape",
        "-e",
        "$max_repeat=3;",
        main_tex.name,
    ]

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
            stage=compiler,
            summary=f"Compilation timed out after {timeout}s.",
            log="Check for infinite macros or extremely large uncompressed images causing TeX to hang.",
            status_code=408,
        )

    combined = stdout.decode("utf-8", "ignore") + "\n" + stderr.decode("utf-8", "ignore")

    if not out_pdf.exists() or out_pdf.stat().st_size == 0:
        raise ConversionError(
            stage=compiler,
            summary=extract_latex_error(combined),
            log=combined[-6000:],
        )

    warning = extract_latex_error(combined) if proc.returncode != 0 else ""
    return PdfBuildResult(pdf_path=out_pdf, warning=warning, log=combined[-6000:])
