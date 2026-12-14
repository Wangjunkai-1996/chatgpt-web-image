# The pinned image digest is the amd64 manifest used by the release script.
ARG CGIMG_BASE_PLATFORM=linux/amd64
FROM --platform=$CGIMG_BASE_PLATFORM python:3.12-slim-bookworm@sha256:b8861e6b73ceff1f683a1d3f43cbe8511ccebdec7fd3914d1eddab443ab5ed31 AS base

FROM base AS sqlite-build
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
# Build a patched library on the same glibc as the Python runtime.
ADD --checksum=sha256:c3408626159420e3096ff78825648787eb92e3e1250ecbae1ea096cfeb1fd782 \
    https://www.sqlite.org/2026/sqlite-amalgamation-3550000.zip /tmp/sqlite.zip
WORKDIR /tmp/sqlite-build
RUN python -m zipfile -e /tmp/sqlite.zip . \
    && mkdir /sqlite-runtime \
    && gcc -O2 -fPIC -shared -fstack-protector-strong -D_FORTIFY_SOURCE=2 \
        -Wl,-soname,libsqlite3.so.0 -Wl,-z,relro,-z,now \
        -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_RTREE -DSQLITE_ENABLE_MATH_FUNCTIONS \
        -o /sqlite-runtime/libsqlite3.so.0 sqlite-amalgamation-3550000/sqlite3.c -pthread -ldl -lm

FROM base AS runtime
WORKDIR /app
RUN pip install --no-cache-dir uv==0.11.16
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --link-mode copy
# Keep the locked Python dependencies reusable across SQLite library changes.
COPY --from=sqlite-build /sqlite-runtime/libsqlite3.so.0 /usr/local/lib/cgimg/libsqlite3.so.0
ENV LD_LIBRARY_PATH=/usr/local/lib/cgimg
RUN /app/.venv/bin/python -c 'import sqlite3; db = sqlite3.connect(":memory:"); assert db.execute("SELECT sqlite_version(), sqlite_source_id()").fetchone() == ("3.55.0", "2026-12-07 14:18:39 c63252be05c68d554991a6c822b67595ea358916c16f2c27d1c611000e56a985")'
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
