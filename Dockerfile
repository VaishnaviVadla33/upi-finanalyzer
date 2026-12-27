# Render builds this. Docker is needed because Tesseract is a program, not a Python package.
FROM python:3.11-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

# One thread per receipt is faster on a small server
ENV OMP_THREAD_LIMIT=1 PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# Render's secret files can be read by group 1000
RUN useradd --uid 1000 appuser
USER appuser

# Keep one worker: demo data and the limits on attempts live in its memory
CMD ["sh", "-c", "exec gunicorn app:app --bind 0.0.0.0:${PORT:-5000} --workers 1 --threads 8 --timeout 120"]
