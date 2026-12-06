# TeXForge

**Full-Stack Overleaf-Compatible LaTeX to PDF & Word Compilation Engine**

Live Demo: [texforge.onrender.com](https://texforge.onrender.com)

TeXForge compiles Overleaf `.zip` archives, multi-file `.tex` projects, and raw LaTeX snippets into publication-grade **PDF** and **Word (`.docx`)** files inside a single hardened Docker container.

## Features
- **Overleaf ZIP & Multi-File Support:** Automatically detects the main `.tex` file via `\documentclass` (skipping `subfiles` chapter files) and resolves nested `.bib`, `.cls`, `.sty`, and image assets.
- **Multi-Engine PDF Compilation:** Supports `pdfLaTeX`, `XeLaTeX`, and `LuaLaTeX` via `latexmk` with Overleaf-style resilient builds and non-fatal warning reporting.
- **Flexible Word Exports:**
  - *Word — Editable Equations* (`pandoc --citeproc` with native Word OMML math)
  - *Word — Exact Layout* (`latexmk` → `pdf2docx` preserving complex custom templates)
  - *Combined Bundle* (`PDF` + `DOCX` packaged as a `.zip`)
- **Security & Performance:** Sandboxed `-no-shell-escape` execution, `openin_any=p`/`openout_any=p`, ZIP-slip/symlink/zip-bomb protection, concurrency control, and SHA-256 LRU build caching.

## Project Structure

```text
TeXForge/
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt
├── README.md
├── backend/
│   ├── __init__.py
│   ├── cache.py
│   ├── preprocessor.py
│   ├── pdf_worker.py
│   ├── word_worker.py
│   └── main.py
└── frontend/
    └── index.html
