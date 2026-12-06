import asyncio
from pathlib import Path
from typing import Literal

from .preprocessor import ConversionError

CompilerType = Literal["pdflatex", "xelatex", "lualatex"]

ENGINE_FLAGS = {
    "pdflatex": "-pdf",
    "xelatex": "-xelatex",
    "lualatex": "-lualatex",
}


def extract_latex_error(log_text: str) -> str:
    lines = log_text.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("!"):
            snippet = lines[idx : idx + 3]
            return " | ".join(s.strip() for s in snippet if s.strip())
    return "LaTeX compilation failed. Review the full log below."


async def compile_to_pdf(
    main_tex: Path,
    compiler: CompilerType = "pdflatex",
    timeout: int = 60,
) -> Path:
    project_root = main_tex.parent
    out_pdf = project_root / f"{main_tex.stem}.pdf"

    cmd = [
        "latexmk",
        ENGINE_FLAGS[compiler],
        "-interaction=nonstopmode",
        "-halt-on-error",
        "-no-shell-escape",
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
            log="Check for infinite macros or oversized images causing TeX to hang.",
            status_code=408,
        )

    if proc.returncode != 0 or not out_pdf.exists():
        combined = stdout.decode("utf-8", "ignore") + "\n" + stderr.decode("utf-8", "ignore")
        raise ConversionError(
            stage=compiler,
            summary=extract_latex_error(combined),
            log=combined[-6000:],
        )

    return out_pdf
