FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    texlive-latex-base \
    texlive-latex-recommended \
    texlive-latex-extra \
    texlive-fonts-recommended \
    texlive-fonts-extra \
    texlive-pictures \
    texlive-publishers \
    texlive-plain-generic \
    texlive-xetex \
    texlive-luatex \
    texlive-science \
    texlive-bibtex-extra \
    biber \
    latexmk \
    pandoc \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Block LaTeX from reading or writing outside the job workspace
RUN sed -i 's/openin_any = a/openin_any = p/g' /usr/share/texlive/texmf-dist/web2c/texmf.cnf || true \
    && sed -i 's/openout_any = a/openout_any = p/g' /usr/share/texlive/texmf-dist/web2c/texmf.cnf || true

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY frontend ./frontend

RUN useradd -m runner
USER runner

EXPOSE 7860
CMD ["sh", "-c", "uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
