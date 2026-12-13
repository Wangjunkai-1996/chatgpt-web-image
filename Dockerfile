FROM python:3.12-slim-bookworm@sha256:b8861e6b73ceff1f683a1d3f43cbe8511ccebdec7fd3914d1eddab443ab5ed31
WORKDIR /app
RUN pip install --no-cache-dir uv==0.11.16
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --link-mode copy
COPY README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --link-mode copy \
    && mkdir -p /app/src/cgimg/_vendor/data /data/config \
    && chown -R 10030:10030 /app/src/cgimg/_vendor/data /data
ARG SOURCE_REVISION
LABEL org.opencontainers.image.source="https://github.com/vuhai2002/chatgpt-web-image" \
      org.opencontainers.image.revision="${SOURCE_REVISION}"
ENV CGIMG_SOURCE_REVISION=${SOURCE_REVISION}
ENV APPDATA=/data/config PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10030:10030
EXPOSE 8080
CMD ["/app/.venv/bin/uvicorn", "cgimg.http_api:application", "--factory", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log"]
