"""One isolated image job. Only the selected account is visible to its pool."""
import json
import sys

from cgimg.http_accounts import bind_account, seed_pool_hint


def main():
    bind_account(sys.argv[1])
    from cgimg.http_api import ImageRequest
    from cgimg.http_generate import generate_images
    seed_pool_hint()
    payload = ImageRequest.model_validate(json.load(sys.stdin))
    if payload.n != 1:
        raise ValueError("a worker handles exactly one image")
    print(json.dumps({"data": generate_images(payload)}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # No upstream body, prompt or credentials are emitted on a failed job.
        sys.exit(1)
