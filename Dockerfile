FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN groupadd --gid 10001 orbit && useradd --uid 10001 --gid orbit --no-create-home orbit
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN pip install --no-cache-dir uv==0.11.16 && uv sync --frozen --no-dev
COPY config ./config
COPY examples ./examples
COPY skills ./skills
RUN mkdir /data && chown orbit:orbit /data
USER orbit
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=2)"]
CMD ["/app/.venv/bin/orbit", "--config", "config/production.yaml", "serve", "--host", "0.0.0.0"]
