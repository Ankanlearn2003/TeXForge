import asyncio
import os
import shutil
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


def _read_full_log(log_path: Path, fallback: str) -> str:
    if log_path.exists():
        text = log_path.read_text(encoding="utf-8", errors="ignore")
        if text.strip():
            return text
    return fallback


def extract_latex_error(
    full_log: str,
    main_tex_name: str = "",
    returncode: int = 0,
    is_fatal: bool = False,
) -> str:
    if returncode in (-9, 137):
        return (
            "Out of Memory (SIGKILL): container exceeded Render Free's 512 MB RAM limit "
            "while embedding large figures."
        )

    lines = full_log.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("!"):
            snippet = lines[idx : idx + 2]
            return " | ".join(s.strip() for s in snippet if s.strip())[:350]

    if "No pages of output." in full_log:
        return (
            f"No pages of output while compiling '{main_tex_name}'. "
            "If your ZIP has multiple .tex files, enter the exact Main .tex File."
        )

    if is_fatal:
        return (
            f"No PDF was generated for '{main_tex_name}' (exit code {returncode}). "
            "Expand the compiler log below to inspect details."
        )

    return "Compiled with LaTeX warnings or non-fatal errors."


def _build_tex_env() -> dict[str, str]:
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
    out_dvi = project_root / f"{stem}.dvi"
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
    rc1 = 0
    rc_final = 0

    try:
        report(f"[{compiler}] Pass 1 ({main_tex.name}): Scanning structure...")
        rc1, out1 = await _run_cmd(draft_cmd, project_root, remaining(), env)
        logs.append(out1)

        if rc1 in (-9, 137) or "! Emergency stop." in out1 or "Fatal error occurred" in out1:
            full_log = _read_full_log(log_path, out1)
            header = f"[TeXForge] Main file: {main_tex.name} | Compiler: {compiler} | Pass 1 exit: {rc1}\n\n"
            raise ConversionError(
                stage=compiler,
                summary=extract_latex_error(full_log, main_tex.name, rc1, is_fatal=True),
                log=header + full_log[-8000:],
            )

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

        if idx_path.exists() and idx_path.stat().st_size > 0:
            report("Building document index (makeindex)...")
            _, idx_out = await _run_cmd(["makeindex", f"{stem}.idx"], project_root, remaining(), env)
            logs.append(idx_out)
            ran_aux_tool = True

        needs_pass2 = ran_aux_tool or any(marker in out1 for marker in RERUN_MARKERS)
        if needs_pass2:
            report(f"[{compiler}] Pass 2: Settling citations & cross-references...")
            rc2, out2 = await _run_cmd(draft_cmd, project_root, remaining(), env)
            logs.append(out2)
            if rc2 in (-9, 137):
                full_log = _read_full_log(log_path, "\n".join(logs))
                header = f"[TeXForge] Main file: {main_tex.name} | Compiler: {compiler} | Pass 2 exit: {rc2}\n\n"
                raise ConversionError(
                    stage=compiler,
                    summary=extract_latex_error(full_log, main_tex.name, rc2, is_fatal=True),
                    log=header + full_log[-8000:],
                )

        report(f"[{compiler}] Final pass: Embedding figures & generating PDF...")
        rc_final, out_final = await _run_cmd(final_cmd, project_root, remaining(), env)
        logs.append(out_final)

        # Fallback if the document forced DVI output (\pdfoutput=0)
        if (not out_pdf.exists() or out_pdf.stat().st_size == 0) and out_dvi.exists():
            dvipdf = shutil.which("dvipdfmx")
            if dvipdf:
                report("Converting DVI output to PDF (dvipdfmx)...")
                _, dvi_out = await _run_cmd([dvipdf, out_dvi.name], project_root, remaining(), env)
                logs.append(dvi_out)

    except asyncio.TimeoutError:
        full_log = _read_full_log(log_path, "\n".join(logs))
        header = f"[TeXForge] Main file: {main_tex.name} | Compiler: {compiler} | Timeout: {timeout}s\n\n"
        raise ConversionError(
            stage=compiler,
            summary=f"Compilation timed out after {timeout}s.",
            log=header + full_log[-8000:],
            status_code=408,
        )

    full_log = _read_full_log(log_path, "\n".join(logs))
    header = f"[TeXForge] Main file: {main_tex.name} | Compiler: {compiler} | Exit code: {rc_final}\n\n"

    if not out_pdf.exists() or out_pdf.stat().st_size == 0:
        raise ConversionError(
            stage=compiler,
            summary=extract_latex_error(full_log, main_tex.name, rc_final, is_fatal=True),
            log=header + full_log[-8000:],
        )

    warning = (
        extract_latex_error(full_log, main_tex.name, rc_final, is_fatal=False)
        if (rc_final != 0 or rc1 != 0)
        else ""
    )
    return PdfBuildResult(pdf_path=out_pdf, warning=warning, log=header + full_log[-8000:])
