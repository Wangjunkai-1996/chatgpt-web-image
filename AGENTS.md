# AGENTS.md - guidance for AI agents working on (or with) chatgpt-web-image

Single source of truth for any AI tool (Claude Code, Codex, Cursor, ...) working
on this repo. `CLAUDE.md` just points here. Read this before editing.

## What this is

This repository is maintained for personal learning, engineering research, and
self-testing. The [engineering study notes](docs/specs/2026-12-13-image-refactor/README.md)
trace changes through the code, offline tests, deployment checks, and rollback.

`chatgpt-web-image` generates images through the **ChatGPT web backend**. The
`cgimg` CLI and `cgimg-mcp` stdio server also assemble full-bleed PowerPoint decks.
The private HTTP service exposes Images v2 routes for Sub2API. See the
[engineering entry points](#engineering-entry-points) for each surface.

> Disclaimer: this reverse-engineers ChatGPT's web backend and violates OpenAI's
> ToS. Use a throwaway/secondary account. Details in `README.md`.

## How a *consuming* AI discovers capabilities (no repo scan needed)

When an agent connects to this server over MCP, the server auto-advertises every
tool's name, description (the function docstring), and JSON-Schema input -
including `enum`s for `style` and `thinking`. A consuming agent does **not** read
this repo to call the tools; it gets the contract from the protocol. This file is
for agents that **develop** the repo, and as a human-readable mirror of the tools.

## MCP tools (`src/cgimg/server.py`)

| Tool | Key params (defaults) | Returns |
|------|-----------------------|---------|
| `login_status` | - | `{authed, accounts, ready_count}` |
| `generate_image` | `prompt`, `aspect="16:9"`, `n=1`, `out_dir="out"`, `enhance=True`, `style="auto"`, `thinking="auto"`, `brand_colors`, `reserve_corner`, `ref_image=None`, `ref_mode="style"`, `model=None`, `upscale=False` | `{paths}` |
| `build_pptx` | `image_paths`, `out_path="deck.pptx"`, `aspect="16:9"` | `{path}` |
| `generate_slide_deck` | `prompts`, `aspect`, `out_pptx`, `out_dir`, `enhance=True`, `style="slide"`, `thinking="max"`, `model=None`, `upscale=False` | `{path, image_paths, incomplete, missing_slides, generated, total, reset_at}` |
| `branded_deck` | `logo_path`, `prompts`, ..., `logo_position`, `logo_scale`, `thinking="max"`, `model=None`, `upscale=False` | `{path, image_paths, brand_colors, incomplete, missing_slides, generated, total, reset_at}` |
| `styled_deck` | `ref_image`, `prompts`, ..., `thinking="max"`, `model=None`, `upscale=False` | `{path, image_paths, brand_colors, incomplete, missing_slides, generated, total, reset_at}` |
| `list_models` | - | `{models, newest, default}` |

Set `upscale=True` on an image-generating tool (CLI `--upscale`) to double both native dimensions using local AI super-resolution. The CLI also accepts `cgimg upscale INPUT [--out NEW.png]` for existing static photos and illustrations.

The same functions back the CLI (`uv run cgimg <gen|deck|ppt|branded|styled|login|accounts|logout|models>`).

`login_status` returns the account pool summary from cheap persisted hints
(`{authed, accounts:[{email,type,alive,restore_at}], ready_count}`); the CLI
`accounts` command live-probes for current quota. For generated decks,
`missing_slides` lists omitted prompt numbers in ascending order, starting at 1.
It includes skipped styled slides and slides lost to quota exhaustion.
Complete decks return `[]`. Zero slides on quota exhaustion means `path=null`
and any existing PPTX remains unchanged.

### Parameter value sets (enforced as schema enums - keep in `src/cgimg/types.py`)
- `aspect`: `16:9` `1:1` `3:4` `4:3` `9:16` `3:2` `2:3`, or raw `WxH` (free string, not an enum).
- `style`: `auto` `slide` `fintech`.
- `ref_mode`: `style` `logo` `asset` `render` `restyle` `architecture` - what the
  model does with `ref_image` (instructions in `engine/ref_modes.py`). Render modes
  skip enhance + the offline slide template (prompt sent verbatim).
- `model` (free string, not an enum): the ChatGPT chat model that orchestrates the
  drawing, e.g. `gpt-6`, `gpt-5-6`; `None` keeps the vendor default `gpt-5-5`. The
  image model itself is picked server-side. Valid slugs differ per account:
  `list_models` / `cgimg models` (one probe + 2 light calls). Override is per call via
  `engine/upstream_model.py` (in-memory vendor config, restored after the request).
- `thinking`: `auto` `standard` `extended` `max`. Reasoning effort before drawing;
  higher = better rendered text (esp. Vietnamese diacritics) but slower. Sent to the
  backend as `thinking_effort`; **only these values are valid** (others -> HTTP 422).
  Default is `max` for the deck tools / CLI deck commands (`DECK_THINKING` in
  `types.py`) and `auto` for `generate_image` / CLI `gen`.

## Quick start (dev)

```bash
uv sync --frozen
uv run --frozen --no-sync cgimg --help
uv run --frozen --no-sync pytest -q tests/test_cli.py tests/test_server.py
# For HTTP and vendor work, select the relevant checks below.
```

## Architecture & the vendoring model (READ before editing engine code)

Layout:
- `src/cgimg/` - **our** code: `server.py`, `cli.py`, `sizes.py`, `types.py`,
  `engine/` (`generate.py`, `enhance.py`, `image_thinking.py`, `ref_modes.py`, `upstream_model.py`), `ppt/`, `branding/`,
  `auth/`.
- `src/cgimg/_vendor/` - chatgpt2api, vendored. Two classes of file:
  - **VERBATIM** files come from matching paths in the pinned upstream tree.
  - **LOCAL shims** - ours, never auto-overwritten: `services/account_service.py`
    (account-pool shim - delegates token selection/result/refresh to our
    `AccountPool` via the injected `set_pool_provider`; imports nothing from
    `cgimg`), `services/protocol/__init__.py`,
    `services/storage/factory.py`, `_vendor/__init__.py`.

Rules (important):
- **NEVER hand-edit a VERBATIM `_vendor/` file.** To change vendored behavior, patch
  it from our code. Reference pattern: `engine/image_thinking.py` wraps
  `OpenAIBackendAPI._image_model_settings` at runtime (per-request `thinking_effort`
  on both image requests) so `_vendor/services/openai_backend_api.py` stays
  byte-identical (and thus auto-updatable); `tests/test_image_thinking.py` guards
  the hook across vendor updates.
- `VENDOR_REV` pins the synced upstream commit. Re-sync with
  `scripts/update-vendor.sh` (or `update-vendor.ps1`): it overwrites VERBATIM files,
  leaves shims untouched, warns if upstream changed a shimmed file, and re-pins SHA.
- Run the targeted vendor checks in [Offline development checks](#offline-development-checks)
  after syncing. They cover imports and the explicit `account_service` contract.
  See [NOTICE](NOTICE) for attribution and the LOCAL file list.

## Conventions
- Python 3.12, `uv`. Files < 200 lines, kebab-case names, descriptive comments.
- `thinking`/`style`/`ref_mode` value sets live ONCE in `src/cgimg/types.py` (drives both the
  MCP schema enums and the CLI `choices`). Add new values there, not inline.
- Multi-account auth lives in `auth/`: `store.py` (versioned `auth.json` v2 +
  legacy migration), `pool.py` (`AccountPool` - probe/rotate/decrement/persist),
  `reset_at.py` (parse quota-reset times), `probe.py` (the one network probe). The
  vendored engine reaches the pool ONLY through `set_pool_provider` wired in
  `generate.py`; never import `cgimg.*` from `_vendor/`.
- Plain ASCII punctuation in generated text; **preserve Vietnamese diacritics**.
- Don't commit `auth.json` or any secret.

## Engineering entry points

| Surface | Entry point and code path | Related tests |
|---|---|---|
| `cgimg` CLI | `cgimg.cli:main` for commands and exit codes. [cli.py](src/cgimg/cli.py#L111) | [CLI](tests/test_cli.py) |
| `cgimg-mcp` stdio server | `cgimg.server:main` for tool schemas and deck results. [server.py](src/cgimg/server.py#L177) | [MCP](tests/test_server.py), [partial decks](tests/test_deck_partial.py) |
| HTTP request and response | `cgimg.http_api:application` starts the service. `ImageRequest` and `ImageEditRequest` define inputs. The edit route validates multipart uploads and calls the shared generation handler. [Factory](src/cgimg/http_api.py#L306), [request models](src/cgimg/http_api.py#L37), [edit route](src/cgimg/http_api.py#L274), [uploads](src/cgimg/http_edits.py#L127), [SSE output](src/cgimg/http_image_stream.py#L16) | [HTTP API](tests/test_http_api.py), [edits](tests/test_http_edits.py), [upload deadline](tests/test_http_edit_deadline.py), [SSE](tests/test_http_image_sse.py) |
| HTTP dispatch and child processes | `Dispatcher.generate` owns admission, batch collection, and request counters. Child generation runs in `http_worker.py`. Cleanup tracks unconfirmed exits. [Dispatcher](src/cgimg/http_dispatch.py#L538), [worker](src/cgimg/http_worker.py#L11), [cleanup](src/cgimg/http_worker_cleanup.py#L97) | [dispatch](tests/test_http_dispatch.py), [batch outcomes](tests/test_http_batch_outcomes.py), [worker cleanup](tests/test_http_worker_cleanup.py) |
| HTTP request results | The shared response handler records `image_request_result`. Diagnostics calculate the result and the event log filters and retains it. [Response handler](src/cgimg/http_api.py#L176), [diagnostics](src/cgimg/http_diagnostics.py#L224), [event log](src/cgimg/http_event_log.py) | [request logging](tests/test_http_request_logging.py), [result errors](tests/test_http_result_errors.py) |

Tests can construct `create_app(...)` directly and replace generation with local fixtures. Both `create_app(...)` and `Dispatcher(...)` default to four slots and four-way batch concurrency. Uvicorn calls `application()`, which defaults to four slots and serial batches when the environment does not override them. The image starts one Uvicorn worker. Dispatch slots and the HTTP blocking-thread limiter are process-local. Keep the worker count at one and check the deployed Compose settings for effective limits. [Console scripts](pyproject.toml) · [Dockerfile](Dockerfile) · [Compose](deploy/compose.yml) · [Deployment checks](deploy/README.md#定向验证)

The private HTTP image contract uses `/v2/models`, `/v2/images/generations`, and `/v2/images/edits`. Generation and edits share JSON and SSE response handling. Client requests to Sub2API continue to use its public `/v1`. [HTTP usage](deploy/README.md#sub2api-配置) · [Protocol design](docs/specs/2026-12-13-image-refactor/api-migration.md)

### Offline development checks

Use a prepared local environment and select only the test modules affected by a change. For a vendor sync, run the import and contract checks together.

```bash
uv run --frozen --no-sync pytest -q tests/test_vendor_import.py tests/test_vendor_contract.py
```

CLI and MCP tests exercise local behavior. Offline HTTP tests use an in-process app and local worker fixtures. Container startup checks cover the runtime image and shutdown. Live integration covers the gateway, upstream, and delivered image. [Deployment guide](deploy/README.md#定向验证)

For an HTTP release, use `bash deploy/build-image.sh <git-revision>` on the Mac. Keep the same BuildKit builder across releases to reuse locked dependencies. [Release build](deploy/README.md#构建发布镜像)

## Gotchas
- Vietnamese text garbled in an image -> use `thinking="max"`, often with
  `--no-enhance` + a verbatim prompt.
- Generation is slow (~30-120s; higher `thinking` is slower). Expected, not a hang.
- Auth token: `%APPDATA%\cgimg\auth.json` (Windows) / `~/.config/cgimg/auth.json`.
  Now a v2 multi-account file (`{version, accounts:[...]}`); a legacy single-account
  file auto-migrates on first read. Re-run `cgimg login` if expired.
- Image quota is per ChatGPT account (free ~ a few/day). Log in several accounts
  (`cgimg login` repeatedly - sign out of chatgpt.com or use incognito to add a
  different one); the pool auto-rotates when one runs dry. `cgimg accounts` shows
  live quota; `cgimg logout <sel>|--all` removes. A deck that outruns total quota
  returns a PARTIAL deck (`incomplete/missing_slides/generated/total/reset_at`). Rotating many
  accounts raises ban risk - use throwaway accounts.
- Probing is NOT free and can get an account's SESSION REVOKED. `get_user_info`
  (used by `cgimg accounts`, login, and pool selection) makes 3 backend calls;
  hammering it across accounts in a short window trips OpenAI's abuse detection and
  revokes the session - then `/backend-api/me` returns 401 even though the access
  token's JWT `exp` is still in the future, AND the refresh_token also 401s (so
  force-refresh cannot recover it). This is revocation, NOT a 429 rate-limit:
  waiting does not help; `cgimg login` again restores the account (the tokens are
  dead, not the account). Probe sparingly - don't loop `cgimg accounts`, and prefer
  the cheap hint-based `login_status` over live probes. (Observed 2026-06: ~30 rapid
  probe rounds on 2 throwaway free accounts revoked both; re-login fixed them.)
- `scratch/` is gitignored - the update-vendor upstream checkout lives there.

## Pointers
- `README.md` - user-facing install + usage.
- [Image service engineering plan](docs/specs/2026-12-13-image-refactor/README.md) - current status and scoped checks. Other entries in `docs/specs/` and `docs/plans/` include historical snapshots.
- `NOTICE` - vendoring attribution + the LOCAL-file list.
