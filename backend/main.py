import asyncio
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import List, Literal

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response

from .cache import BuildCache, CachedArtifact
from .pdf_worker import CompilerType, compile_to_pdf
from .preprocessor import (
    ConversionError,
    compute_build_key,
    create_workspace,
    detect_compiler,
    find_main_tex,
    optimize_project_images,
    prepare_workspace,
    sanitize_filename,
)
from .word_worker import (
    compile_both_bundle,
    convert_via_pdf_layout,
    convert_with_pandoc,
)

OutputFormat = Literal["pdf", "docx_pandoc", "docx_layout", "both"]

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
FRONTEND_INDEX = Path(__file__).resolve().parent.parent / "frontend" / "index.html"
JOB_TTL_SECONDS = 600


@dataclass
class JobRecord:
    job_id: str
    status: Literal["queued", "running", "done", "error"]
    workdir: Path | None
    stage_text: str = "Queued..."
    compiler_used: str = ""
    output_path: Path | None = None
    cached_artifact: CachedArtifact | None = None
    filename: str = ""
    media_type: str = ""
    warning: str = ""
    build_log: str = ""
    cache_hit: bool = False
    error_stage: str = ""
    error_summary: str = ""
    error_log: str = ""
    created_at: float = 0.0
    finished_at: float | None = None


BUILD_SEMAPHORE = asyncio.Semaphore(1)
BUILD_CACHE = BuildCache(max_items=5, max_item_bytes=5 * 1024 * 1024)
JOBS: dict[str, JobRecord] = {}


def cleanup_expired_jobs() -> None:
    now = time.monotonic()
    expired = [
        jid for jid, job in JOBS.items()
        if job.finished_at is not None and (now - job.finished_at) > JOB_TTL_SECONDS
    ]
    for jid in expired:
        job = JOBS.pop(jid, None)
        if job and job.workdir:
            shutil.rmtree(job.workdir, ignore_errors=True)


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(120)
        cleanup_expired_jobs()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="TeXForge", version="2.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)


async def _run_job(
    job: JobRecord,
    workdir: Path,
    main_tex: Path,
    output_format: OutputFormat,
    compiler: str,
    optimize_images: bool,
    cache_key: str,
) -> None:
    def set_stage(msg: str) -> None:
        job.stage_text = msg

    try:
        async with BUILD_SEMAPHORE:
            job.status = "running"
            job.compiler_used = compiler

            if optimize_images:
                set_stage("Optimizing oversized figures (300 DPI print cap)...")
                await asyncio.to_thread(optimize_project_images, workdir)

            if output_format == "pdf":
                pdf_res = await compile_to_pdf(
                    main_tex, compiler=compiler, on_stage=set_stage
                )
                out_path = pdf_res.pdf_path
                warning = pdf_res.warning
                build_log = pdf_res.log
                media_type = "application/pdf"
            elif output_format == "docx_pandoc":
                set_stage("Converting LaTeX to editable Word via Pandoc...")
                out_path, build_log = await convert_with_pandoc(main_tex)
                warning = ""
                media_type = DOCX_MIME
            elif output_format == "docx_layout":
                out_path, warning, build_log = await convert_via_pdf_layout(
                    main_tex, compiler=compiler, on_stage=set_stage
                )
                media_type = DOCX_MIME
            else:
                out_path, warning, build_log = await compile_both_bundle(
                    main_tex, compiler=compiler, on_stage=set_stage
                )
                media_type = "application/zip"

            safe_name = sanitize_filename(out_path.name)
            file_size = out_path.stat().st_size

            if file_size <= BUILD_CACHE.max_item_bytes:
                artifact = CachedArtifact(
                    content=out_path.read_bytes(),
                    filename=safe_name,
                    media_type=media_type,
                    warning=warning,
                    log=build_log,
                )
                BUILD_CACHE.put(cache_key, artifact)
                job.cached_artifact = artifact
                if job.workdir:
                    shutil.rmtree(job.workdir, ignore_errors=True)
                    job.workdir = None
            else:
                job.output_path = out_path

            job.filename = safe_name
            job.media_type = media_type
            job.warning = warning
            job.build_log = build_log
            job.stage_text = "Completed"
            job.status = "done"

    except ConversionError as err:
        job.status = "error"
        job.error_stage = err.stage
        job.error_summary = err.summary
        job.error_log = err.log
        if job.workdir:
            shutil.rmtree(job.workdir, ignore_errors=True)
            job.workdir = None
    except Exception as exc:
        job.status = "error"
        job.error_stage = "server"
        job.error_summary = str(exc) or "Unexpected compilation failure."
        job.error_log = str(exc)
        if job.workdir:
            shutil.rmtree(job.workdir, ignore_errors=True)
            job.workdir = None
    finally:
        job.finished_at = time.monotonic()


@app.get("/")
async def serve_ui():
    return FileResponse(FRONTEND_INDEX)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "TeXForge", "version": "2.0.0"}


@app.post("/api/jobs")
async def create_job(
    files: List[UploadFile] | None = File(default=None),
    raw_latex: str | None = Form(default=None),
    output_format: OutputFormat = Form(default="pdf"),
    compiler: CompilerType = Form(default="auto"),
    optimize_images: bool = Form(default=True),
    main_file: str | None = Form(default=None),
):
    cleanup_expired_jobs()
    workdir = create_workspace()

    try:
        await prepare_workspace(workdir, files, raw_latex)
        main_tex = find_main_tex(workdir, main_file)
        resolved_compiler = detect_compiler(main_tex, compiler)
        cache_key = await asyncio.to_thread(
            compute_build_key, workdir, output_format, resolved_compiler, optimize_images, main_tex
        )
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise

    job_id = uuid.uuid4().hex
    now = time.monotonic()

    cached = BUILD_CACHE.get(cache_key)
    if cached is not None:
        shutil.rmtree(workdir, ignore_errors=True)
        JOBS[job_id] = JobRecord(
            job_id=job_id,
            status="done",
            workdir=None,
            stage_text="Served from cache",
            compiler_used=resolved_compiler,
            cached_artifact=cached,
            filename=cached.filename,
            media_type=cached.media_type,
            warning=cached.warning,
            build_log=cached.log,
            cache_hit=True,
            created_at=now,
            finished_at=now,
        )
        return {"job_id": job_id, "status": "done"}

    job = JobRecord(
        job_id=job_id,
        status="queued",
        workdir=workdir,
        compiler_used=resolved_compiler,
        created_at=now,
    )
    JOBS[job_id] = job
    asyncio.create_task(
        _run_job(job, workdir, main_tex, output_format, resolved_compiler, optimize_images, cache_key)
    )

    return {"job_id": job_id, "status": "queued", "stage_text": "Queued..."}


@app.get("/api/jobs/{job_id}")
async def get_job_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired.")

    payload = {
        "job_id": job.job_id,
        "status": job.status,
        "stage_text": job.stage_text,
        "compiler_used": job.compiler_used,
        "filename": job.filename,
        "media_type": job.media_type,
        "warning": job.warning,
        "log": job.build_log,
        "cache_hit": job.cache_hit,
    }
    if job.status == "error":
        payload.update(
            {
                "stage": job.error_stage,
                "summary": job.error_summary,
                "log": job.error_log,
            }
        )
    return payload


@app.get("/api/jobs/{job_id}/download")
async def download_job_output(job_id: str, inline: bool = Query(default=False)):
    job = JOBS.get(job_id)
    if not job or job.status != "done":
        raise HTTPException(status_code=404, detail="Output not ready or expired.")

    disposition = "inline" if inline else "attachment"

    if job.cached_artifact is not None:
        return Response(
            content=job.cached_artifact.content,
            media_type=job.cached_artifact.media_type,
            headers={
                "Content-Disposition": f'{disposition}; filename="{job.cached_artifact.filename}"'
            },
        )

    if not job.output_path or not job.output_path.exists():
        raise HTTPException(status_code=410, detail="Output file expired. Please recompile.")

    return FileResponse(
        path=job.output_path,
        media_type=job.media_type,
        headers={
            "Content-Disposition": f'{disposition}; filename="{job.filename}"'
        },
    )
