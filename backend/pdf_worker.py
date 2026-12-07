import asyncio
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from .preprocessor import ConversionError

CompilerType = Literal["auto", "pdflatex", "xelatex", "lualatex"]

DRAFT_FLAGS = {
    "pdflatex": "-draftmode",
    "lualatex": "-draftmode",
    "xelatex": "-no-pdf",
}

RERUN_MARKERS = (
    "Rerun to get cross-references right",
    "Rerun to get outlines right",
    "Label(s) may have changed",
    "Citation(s) may have changed",
    "Table widths have changed",
    "Please (re)run Biber",
    "There were undefined references",
)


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


def _read_log_tail(log_path: Path, fallback: str, max_chars: int = 8000) -> str:
    if log_path.exists():
        text = log_path.read_text(encoding="utf-8", errors="ignore")
        if text.strip():
            return text[-max_chars:]
    return fallback[-max_chars:]


def _build_tex_env() -> dict[str, str]:
    """Allow TeX/BibTeX to automatically find .cls, .sty, and .bib files in subfolders."""
    env = os.environ.copy()
    for var in ("TEXINPUTS", "BIBINPUTS", "BSTINPUTS"):
        env[var] = ".//:" + env.get(var, "")
    return env


async def _run_cmd(
    cmd: list[str],
    cwd: Path,
    timeout: float,
    env: dict[str, str],
) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=max(1.0, timeout))
    except asyncio.TimeoutError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        raise

    combined = stdout.decode("utf-8", "ignore") + "\n" + stderr.decode("utf-8", "ignore")
    return proc.returncode or 0, combined


async def compile_to_pdf(
    main_tex: Path,
    compiler: str = "pdflatex",
    timeout: int = 600,
    on_stage: Callable[[str], None] | None = None,
) -> PdfBuildResult:
    project_root = main_tex.parent
    stem = main_tex.stem
    out_pdf = project_root / f"{stem}.pdf"
    log_path = project_root / f"{stem}.log"
    aux_path = project_root / f"{stem}.aux"
    bcf_path = project_root / f"{stem}.bcf"
    idx_path = project_root / f"{stem}.idx"

    env = _build_tex_env()
    deadline = time.monotonic() + timeout
    logs: list[str] = []

    def report(stage: str) -> None:
        if on_stage:
            on_stage(stage)

    def remaining() -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise asyncio.TimeoutError
        return rem

    base_cmd = [compiler, "-interaction=nonstopmode", "-no-shell-escape"]
    draft_cmd = [*base_cmd, DRAFT_FLAGS[compiler], main_tex.name]
    final_cmd = [*base_cmd, main_tex.name]

    try:
        # Pass 1: Fast draft pass (no PDF writing or image encoding)
        report(f"[{compiler}] Pass 1: Scanning structure & references...")
        rc1, out1 = await _run_cmd(draft_cmd, project_root, remaining(), env)
        logs.append(out1)

        if "! Emergency stop." in out1 or "Fatal error occurred" in out1:
            tail = _read_log_tail(log_path, out1)
            raise ConversionError(
                stage=compiler,
                summary=extract_latex_error(tail),
                log=tail,
            )

        # Bibliography pass (Biber or BibTeX)
        ran_aux_tool = False
        if bcf_path.exists():
            bcf_text = bcf_path.read_text(encoding="utf-8", errors="ignore")
            if "<bcf:datasource" in bcf_text:
                report("Resolving bibliography (Biber)...")
                _, bib_out = await _run_cmd(["biber", stem], project_root, remaining(), env)
                logs.append(bib_out)
                ran_aux_tool = True
        elif aux_path.exists():
            aux_text = aux_path.read_text(encoding="utf-8", errors="ignore")
            if "\\bibdata{" in aux_text:
                report("Resolving bibliography (BibTeX)...")
                _, bib_out = await _run_cmd(["bibtex", stem], project_root, remaining(), env)
                logs.append(bib_out)
                ran_aux_tool = True

        # Index pass (if \makeindex generated an .idx file)
        if idx_path.exists() and idx_path.stat().st_size > 0:
            report("Building document index (makeindex)...")
            _, idx_out = await _run_cmd(["makeindex", f"{stem}.idx"], project_root, remaining(), env)
            logs.append(idx_out)
            ran_aux_tool = True

        # Pass 2: Fast draft pass to settle TOC, citations, and page numbers
        needs_pass2 = ran_aux_tool or any(marker in out1 for marker in RERUN_MARKERS)
        if needs_pass2:
            report(f"[{compiler}] Pass 2: Settling citations, TOC & cross-references...")
            _, out2 = await _run_cmd(draft_cmd, project_root, remaining(), env)
            logs.append(out2)

        # Final Pass: Render figures and write publication PDF once
        report(f"[{compiler}] Final pass: Embedding figures & generating PDF...")
        rc_final, out_final = await _run_cmd(final_cmd, project_root, remaining(), env)
        logs.append(out_final)

    except asyncio.TimeoutError:
        tail = _read_log_tail(log_path, "\n".join(logs))
        raise ConversionError(
            stage=compiler,
            summary=f"Compilation timed out after {timeout}s.",
            log="Last lines from TeX log before timeout:\n\n" + tail,
            status_code=408,
        )

    full_log = _read_log_tail(log_path, "\n".join(logs))

    if not out_pdf.exists() or out_pdf.stat().st_size == 0:
        raise ConversionError(
            stage=compiler,
            summary=extract_latex_error(full_log),
            log=full_log,
        )

    warning = extract_latex_error(full_log) if (rc_final != 0 or rc1 != 0) else ""
    return PdfBuildResult(pdf_path=out_pdf, warning=warning, log=full_log)
