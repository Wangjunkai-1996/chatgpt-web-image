"""Export synthetic HTTP response bodies for the image gateway tests.

Run from the repository root with .venv/bin/python -B -m tests.export_image_http_fixtures.
"""
import json
import time
from itertools import product
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from cgimg import http_api, http_image_stream
from cgimg.http_dispatch import Dispatcher
from cgimg.http_image_trace import ImageResultError
from tests.test_http_api import KEY
from tests.test_http_api_migration import CREATED
from tests.test_http_dispatch import accounts
from tests.test_http_image_sse import completed_image
from tests.test_http_image_v2 import post


def fixtures():
    records = []
    png = completed_image()
    with MonkeyPatch.context() as patch:
        patch.delenv("CGIMG_IMAGE_EVENT_LOG_DIR", raising=False)
        patch.setenv("CGIMG_TASK_TIMEOUT", "30")
        clock = SimpleNamespace(time=lambda: CREATED, monotonic=time.monotonic)
        patch.setattr(http_api, "time", clock)
        patch.setattr(http_image_stream, "time", clock)
        app = http_api.create_app(KEY, enable_v2=True)
        app.state.accounts = lambda: [object()]
        with TestClient(app) as client:
            for version, route, scenario, stream in product(
                (1, 2), ("generate", "edit"), ("capacity", "result_timeout", "complete"), (False, True),
            ):
                requested = 1 if scenario == "complete" else 4
                rows, calls = accounts(3), []
                image = png if stream else {"b64_json": png["b64_json"]}

                def run(identifier, _payload):
                    calls.append(identifier)
                    if scenario == "capacity" and len(calls) == 2:
                        rows.clear()
                    if scenario == "result_timeout" and len(calls) == 3:
                        raise ImageResultError("result_poll_timeout")
                    return [image]

                dispatcher = Dispatcher(max_concurrency=1, batch_concurrency=1,
                                        load_accounts=lambda: rows, run_image=run)
                try:
                    app.state.generate = dispatcher.generate
                    response = post(client, version, route, stream=stream, count=requested)
                finally:
                    dispatcher.close()
                response.raise_for_status()
                record = {"version": version, "route": route, "scenario": scenario, "stream": stream,
                          "requested": requested, "status": response.status_code,
                          "content_type": response.headers["content-type"], "body": response.text}
                records.append(record)
                if stream and scenario in ("complete", "capacity"):
                    delivered = 1 if scenario == "complete" else 2
                    frames = response.text.split("\n\n", delivered)
                    assert len(frames) == delivered + 1
                    records.append({**record, "scenario": "truncated_single" if delivered == 1 else "truncated",
                                    "body": "\n\n".join(frames[:delivered]) + "\n\n"})
    return records


if __name__ == "__main__":
    print(json.dumps(fixtures()))
