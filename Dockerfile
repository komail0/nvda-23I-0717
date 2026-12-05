FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# dependencies first so code edits don't invalidate this layer
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY pyproject.toml ./
COPY src/ src/
COPY mock/ mock/
COPY tests/ tests/
COPY scripts/ scripts/
RUN pip install --no-deps . \
 && useradd --uid 1000 --create-home app \
 && mkdir -p /evidence /models \
 && chown app:app /evidence /models

USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]
CMD ["uvicorn", "nvda.api:app", "--host", "0.0.0.0", "--port", "8000"]
