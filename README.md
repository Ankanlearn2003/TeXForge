---
title: TeXForge
emoji: 📄
colorFrom: indigo
colorTo: slate
sdk: docker
app_port: 7860
---

# TeXForge

**Full-Stack Overleaf-Compatible LaTeX to PDF & Word Compilation Engine**

TeXForge compiles Overleaf `.zip` projects, multi-file `.tex` uploads, and raw LaTeX snippets into publication-grade **PDF** and **Word (`.docx`)** files inside a single hardened Docker container.

## Features
- **Overleaf ZIP & Multi-File Support:** Automatically detects the entry `.tex` file via `\documentclass` and resolves images, `.bib`, `.cls`, and `.sty` assets.
- **Multi-Engine PDF Compilation:** Supports `pdfLaTeX`, `XeLaTeX`, and `LuaLaTeX` via `latexmk`.
- **Dual Word Export Modes:**
  - *Editable Equations* (`pandoc --citeproc` with native Word OMML math)
  - *Exact Layout* (`latexmk` → `pdf2docx` preserving complex templates)
  - *Combined Bundle* (PDF + DOCX `.zip`)
- **Performance & Sandboxing:** RAM-backed `/dev/shm` workspaces, SHA-256 LRU build caching, `-no-shell-escape`, ZIP-slip/symlink protection, and concurrency limits.

## Quick Start (Docker)

```bash
git clone [https://github.com/Ankanlearn2003/TeXForge.git](https://github.com/Ankanlearn2003/TeXForge.git)
cd TeXForge
docker compose up --build
