"""One isolated image job. Only the selected account is visible to its pool."""
import json
import sys

from cgimg.http_accounts import bind_account, seed_pool_hint


def main():
    work = None
    if len(sys.argv) >= 3:
        from cgimg import http_managed, http_upstream
        work = http_managed.open_work(sys.argv[1], sys.argv[2])
        if len(sys.argv) == 4 and sys.argv[3] == "--maintenance":
            http_upstream.perform_maintenance(work)
            return
    else:
        bind_account(sys.argv[1])
    from cgimg.http_api import ImageEditRequest, ImageRequest
    from cgimg.http_generate import generate_images
    if work is None:
        seed_pool_hint()
    raw = json.load(sys.stdin)
    request_type = ImageEditRequest if isinstance(raw, dict) and "reference_images" in raw else ImageRequest
    payload = request_type.model_validate(raw)
    if payload.n != 1:
        raise ValueError("a worker handles exactly one image")
    print(json.dumps({"data": generate_images(payload, work=work)}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        from cgimg.http_image_output import InvalidImageOutput
        from cgimg.super_resolution import SuperResolutionError
        if isinstance(exc, InvalidImageOutput):
            print("invalid_image")
        elif isinstance(exc, SuperResolutionError):
            print("upscale_failed")
        # No upstream body, prompt or credentials are emitted on a failed job.
        sys.exit(1)
