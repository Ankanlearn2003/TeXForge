import asyncio
import shutil
from pathlib import Path
from typing import List, Literal
from urllib.parse import quote

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response

from .cache import BuildCache, CachedArtifact
from .pdf_worker import CompilerType, compile_to_pdf
from .preprocessor import (
    ConversionError,
    compute_build_key,
    create_workspace,
    find_main_tex,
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

app = FastAPI(title="TeXForge", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Cache", "X-Build-Warning"],
)

BUILD_SEMAPHORE = asyncio.Semaphore(1)
BUILD_CACHE = BuildCache(max_items=5, max_item_bytes=5 * 1024 * 1024)


@app.get("/")
async def serve_ui():
    return FileResponse(FRONTEND_INDEX)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "TeXForge"}


@app.post("/api/convert")
async def convert_latex(
    files: List[UploadFile] | None = File(default=None),
    raw_latex: str | None = Form(default=None),
    output_format: OutputFormat = Form(default="pdf"),
    compiler: CompilerType = Form(default="pdflatex"),
    main_file: str | None = Form(default=None),
):
    workdir = create_workspace()
    try:
        await prepare_workspace(workdir, files, raw_latex)
        main_tex = find_main_tex(workdir, main_file)
        cache_key = compute_build_key(workdir, output_format, compiler, main_tex)

        cached = BUILD_CACHE.get(cache_key)
        if cached is not None:
            headers = {
                "Content-Disposition": f'attachment; filename="{cached.filename}"',
                "X-Cache": "HIT",
            }
            if cached.warning:
                headers["X-Build-Warning"] = quote(cached.warning)
            return Response(
                content=cached.content,
                media_type=cached.media_type,
                headers=headers,
            )

        warning = ""
        async with BUILD_SEMAPHORE:
            if output_format == "pdf":
                pdf_res = await compile_to_pdf(main_tex, compiler=compiler)
                out_path = pdf_res.pdf_path
                warning = pdf_res.warning
                media_type = "application/pdf"
            elif output_format == "docx_pandoc":
                out_path = await convert_with_pandoc(main_tex)
                media_type = DOCX_MIME
            elif output_format == "docx_layout":
                out_path, warning = await convert_via_pdf_layout(main_tex, compiler=compiler)
                media_type = DOCX_MIME
            else:
                out_path, warning = await compile_both_bundle(main_tex, compiler=compiler)
                media_type = "application/zip"

            payload = out_path.read_bytes()
            safe_out_name = sanitize_filename(out_path.name)

        BUILD_CACHE.put(
            cache_key,
            CachedArtifact(
                content=payload,
                filename=safe_out_name,
                media_type=media_type,
                warning=warning,
            ),
        )

        headers = {
            "Content-Disposition": f'attachment; filename="{safe_out_name}"',
            "X-Cache": "MISS",
        }
        if warning:
            headers["X-Build-Warning"] = quote(warning)

        return Response(
            content=payload,
            media_type=media_type,
            headers=headers,
        )

    except ConversionError as err:
        return JSONResponse(
            status_code=err.status_code,
            content={
                "status": "error",
                "stage": err.stage,
                "summary": err.summary,
                "log": err.log,
            },
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
