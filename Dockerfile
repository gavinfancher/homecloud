# homecloud: one image. FastAPI serves the API under /api and the pages (frontend/static) at
# everything else, so the browser talks to one origin. The pages are plain files: no build step.
# Build context is the repo root.
#
#   docker build -t homecloud .
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# Dependencies first, code second: dependencies change rarely, so this layer is usually cached.
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY backend/app ./app
COPY frontend/static ./static

# A plain user that never writes to its own files, so Kubernetes can mount them read-only.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin homecloud
USER 10001

ENV HOMECLOUD_STATIC_DIR=/app/static
EXPOSE 8000
# Requests arrive through Traefik, so trust its X-Forwarded-For: that's how the sign-in throttle
# sees each visitor's own address. (The NetworkPolicy lets only Traefik reach this port.)
CMD ["/app/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
