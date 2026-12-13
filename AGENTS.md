# AGENTS.md - guidance for AI agents working on (or with) chatgpt-web-image

Single source of truth for any AI tool (Claude Code, Codex, Cursor, ...) working
on this repo. `CLAUDE.md` just points here. Read this before editing.

## What this is

`chatgpt-web-image` (CLI `cgimg`, MCP server `cgimg-mcp`) generates images through the **ChatGPT
web backend** (no API key - it drives a logged-in ChatGPT account over OAuth) and
assembles them into full-bleed PowerPoint decks (plain, brand-aware, or
reference-styled).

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
- `aspect`: `16:9` `1:1` `3:4` `4:3` `9:16`, or raw `WxH` (free string, not an enum).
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
uv sync
uv run cgimg login                              # then: cgimg login --callback "<url>"
uv run pytest                                   # all tests must pass
uv run cgimg gen "test" --aspect 4:3 --thinking max --no-enhance
```

## Architecture & the vendoring model (READ before editing engine code)

Layout:
- `src/cgimg/` - **our** code: `server.py`, `cli.py`, `sizes.py`, `types.py`,
  `engine/` (`generate.py`, `enhance.py`, `image_thinking.py`, `ref_modes.py`, `upstream_model.py`), `ppt/`, `branding/`,
  `auth/`.
- `src/cgimg/_vendor/` - chatgpt2api, vendored. Two classes of file:
  - **VERBATIM** - byte-identical to upstream, auto-re-pulled. Everything except:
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
- `tests/test_vendor_contract.py` fails if upstream starts calling an
  `account_service` method our shim does not handle explicitly. Keep it green after
  every vendor update.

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
- `docs/specs/`, `docs/plans/` - historical design/plan snapshot (2026-06-06).
- `NOTICE` - vendoring attribution + the LOCAL-file list.
