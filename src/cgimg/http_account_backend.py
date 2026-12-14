"""HTTP account backend selection shared by the service and workers."""
import os


BACKEND_ENV = "CGIMG_HTTP_ACCOUNT_BACKEND"
JSON = "json"
SQLITE_READONLY = "sqlite-readonly"
SQLITE = "sqlite"
# Internal child marker. The application configuration never accepts it.
SQLITE_WORKER = "sqlite-worker"


def configured_backend():
    backend = os.environ.get(BACKEND_ENV, JSON)
    if backend not in {JSON, SQLITE_READONLY, SQLITE}:
        raise RuntimeError("Invalid HTTP account backend configuration")
    return backend
