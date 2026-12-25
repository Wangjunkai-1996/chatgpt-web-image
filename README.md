# chatgpt-web-image

**Personal learning, engineering research, and self-testing project.** The offline
tests and deployment notes cover HTTP API design, concurrent request handling,
SQLite persistence, and release verification.

Generate images through the ChatGPT web backend with logged-in (free) ChatGPT accounts, no API key, and assemble them into full-bleed PowerPoint decks (brand-aware and reference-styled). Ships a CLI (`cgimg`) and an MCP server (`cgimg-mcp`).

## ⚠️ Disclaimer

This project is provided **for personal learning and research only**. It **reverse-engineers the ChatGPT web backend**:

- **Not affiliated with, endorsed by, or sponsored by OpenAI.**
- Using it **violates OpenAI's Terms of Service**. Your account may be rate-limited or **permanently banned**.
- **Use a throwaway / secondary account — never your important one.**

Provided **as-is, with no warranty**. You assume all risk. If you are not comfortable with these terms, do not use this software.

## What it does

- Generates images from text prompts at a chosen aspect ratio (16:9, 1:1, 3:4, 4:3, 9:16, 3:2, 2:3, or raw `WxH`).
- **Reasoning effort** (`thinking`) offers `auto`, `standard`, `extended`, and `max` before drawing. Higher effort can help with rendered text such as Vietnamese diacritics and can take longer.
- **Auto-enhancement** expands prompts through the text model. `auto` is the general style. `slide` and `fintech` are presentation styles.
- Builds full-bleed PowerPoint (`.pptx`) decks from a set of images.
- **Branded decks**: auto-detects brand colors from your logo, generates slides in those colors, and composites your logo onto every slide.
- **Styled decks**: matches the design style and palette of a reference image (without copying its text/content).
- **Multiple accounts (auto-rotation)**: log in several ChatGPT accounts; the tool probes each account's remaining image quota and rotates to the next when one runs dry, so several free accounts' daily caps combine into one deck. If all run out mid-deck you get a partial deck plus when quota resets.
- Works as an MCP server across **Claude Code, Codex, and Antigravity** over stdio.
- Multi-account, fully local auth - your tokens never leave your machine.

For the private HTTP service, see the [deployment and offline checks guide](deploy/README.md) and the [engineering study notes](docs/specs/2026-12-13-image-refactor/README.md).

## Requirements

- **[uv](https://docs.astral.sh/uv/)** — handles Python and dependencies (you do **not** need to install Python separately; `uv` fetches Python 3.12 automatically).
- **git**
- A **ChatGPT account** (use a secondary one — see disclaimer)

Install `uv` (one time per machine):

```powershell
# Windows (PowerShell)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```
```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## Install

### One-click installer (recommended)

After cloning, run the installer — it installs `uv` if missing, syncs deps, walks you through login, and registers the MCP server:

```bash
git clone https://github.com/vuhai2002/chatgpt-web-image.git
cd chatgpt-web-image
```
```powershell
# Windows (PowerShell) — or right-click install.ps1 -> Run with PowerShell
powershell -ExecutionPolicy Bypass -File install.ps1
```
```bash
# macOS / Linux
bash install.sh
```

### Manual install

```bash
git clone https://github.com/vuhai2002/chatgpt-web-image.git
cd chatgpt-web-image
uv sync
uv run cgimg login
# A browser opens -> log into ChatGPT -> you land on a platform.openai.com page (it may say "Oops").
# Copy the FULL callback URL from the address bar, then run:
uv run cgimg login --callback "<paste the callback URL here>"
```

> If you keep your repo **private**, the cloning machine must be signed into a GitHub account with access (e.g. `gh auth login`).

### Why login is two steps

Login uses OAuth with PKCE. Step 1 builds the authorization URL and stashes a one-time secret (the PKCE *verifier*) on disk. Step 2 exchanges the code in the callback URL for tokens — and that exchange needs the **same verifier** that step 1 generated. Splitting it into two commands lets the verifier persist between building the URL and redeeming the code, instead of being lost when the browser hands control back to you.

## Register as an MCP server

The config is the **same shape for Claude Code, Codex, and Antigravity**:

```json
{
  "mcpServers": {
    "chatgpt-web-image": {
      "command": "uv",
      "args": ["run", "cgimg-mcp"],
      "cwd": "<absolute path to the cloned repo>"
    }
  }
}
```

Replace `cwd` with the absolute path where you cloned the repo (e.g. `D:\\chatgpt-web-image` on Windows — note the doubled backslashes in JSON). For Claude Code you can instead run:

```bash
claude mcp add chatgpt-web-image -s user -- uv run --directory "<absolute path to the cloned repo>" cgimg-mcp
```

`-s user` makes the server available in every folder; `--directory` lets `uv` find the project from any working directory. In PowerShell, quote the separator as `'--'` (PowerShell strips a bare `--` before native commands).

## MCP tools

Seven tools are exposed by the server (`src/cgimg/server.py`):

| Tool | Params | Returns | Description |
|------|--------|---------|-------------|
| `login_status` | — | `{authed, accounts, ready_count}` | List logged-in accounts (cheap, hint-based; use the CLI `cgimg accounts` for live quota). |
| `generate_image` | `prompt`, `aspect="16:9"`, `n=1`, `out_dir="out"`, `enhance=True`, `style="auto"`, `thinking="auto"`, `brand_colors=None`, `reserve_corner=None`, `ref_image=None`, `ref_mode="style"`, `model=None`, `upscale=False` | `{paths}` | Generate `n` image(s) from a prompt, optionally with a reference image (see below). Returns saved PNG paths. |
| `build_pptx` | `image_paths`, `out_path="deck.pptx"`, `aspect="16:9"` | `{path}` | Assemble existing images into a full-bleed PPTX. |
| `generate_slide_deck` | `prompts`, `aspect="16:9"`, `out_pptx="deck.pptx"`, `out_dir="out"`, `enhance=True`, `style="slide"`, `thinking="max"`, `brand_colors=None`, `reserve_corner=None`, `model=None`, `upscale=False` | `{path, image_paths, incomplete, missing_slides, generated, total, reset_at}` | Generate one image per prompt (one slide each, named `s01.png`...), then assemble into a PPTX. Returns a partial deck (`incomplete=true`) if accounts run out of quota. |
| `branded_deck` | `logo_path`, `prompts`, `aspect="16:9"`, `out_pptx="deck.pptx"`, `out_dir="out"`, `logo_position="top-left"`, `logo_scale=0.15`, `thinking="max"`, `model=None`, `upscale=False` | `{path, image_paths, brand_colors, incomplete, missing_slides, generated, total, reset_at}` | Auto-detects brand colors from the logo, generates slides in those colors, and composites the **original logo** onto each slide. |
| `styled_deck` | `ref_image`, `prompts`, `aspect="16:9"`, `out_pptx="deck.pptx"`, `out_dir="out"`, `thinking="max"`, `model=None`, `upscale=False` | `{path, image_paths, brand_colors, incomplete, missing_slides, generated, total, reset_at}` | Uses your slide content and a reference image's design style and colors. |
| `list_models` | - | `{models, newest, default}` | Chat models the accounts may use as `model` (e.g. `gpt-6`); `newest` = highest plain `gpt-N`, `default` = `gpt-5-5`. |

For `generate_slide_deck` / `branded_deck` / `styled_deck`, each prompt is the **content of one slide** — pass raw slide content and the enhancer designs it.

All three tools return `missing_slides` as a sorted list of original prompt numbers starting at 1.
For prompts A, B, C, D, a styled deck that skips B after three attempts and runs out of quota at D
returns `missing_slides: [2, 4]`. The PPTX and `image_paths` contain A and C in that order.
Complete decks return `[]`. If quota runs out before any slide is ready, `path` is `null`,
`image_paths` is empty, and any existing PPTX stays untouched. `reset_at` is null when unknown.
Strict MCP clients should accept `missing_slides` as optional before upgrading the server.
Older servers omit it, so the exact missing positions may be unknown.

### Reference image (`ref_image` + `ref_mode`)

`generate_image` (and CLI `gen --ref-image ... --ref-mode ...`) can attach an image the model SEES while drawing, like dragging it into ChatGPT:

| `ref_mode` | Effect |
|------------|--------|
| `style` (default) | Borrow color, composition, and lighting while using the content you specify. `style=slide` and `style=fintech` use instructions for a new slide. |
| `logo` (alias `asset`) | Ask the model to preserve the logo's text, colors, shape, and proportions. Use `branded_deck` for direct compositing of the original logo file. |
| `render` (aliases `restyle`, `architecture`) | The reference is a 3D render of a building (Blender, SketchUp, Lumion...). Massing, floors, openings, roof and camera stay; only materials, lighting and landscaping change. The prompt is sent verbatim (no enhance / slide template / brand colors). |

```bash
uv run cgimg gen "A red bicycle in a concrete studio" --ref-image lighting.png --ref-mode style --no-enhance
uv run cgimg gen "Indochine style, warm afternoon light" --ref-image render.png --ref-mode render --out out
uv run cgimg gen "Product launch poster" --ref-image logo.png --ref-mode logo
```

## Slide styles

When `enhance=True`, the prompt is expanded by your ChatGPT account's text model before drawing. The `style` argument picks the design treatment:

| Style | Look | Enhancement |
|-------|------|-------------|
| `auto` | General — a dense infographic, or a photographic scene if the prompt names a real scene. | Skipped if the prompt is already long (≥280 chars). |
| `slide` | Clean editorial presentation slide: light cream background, ONE warm accent color, a soft 3D hero visual, slide-number pill, bottom takeaway banner. | **Always runs.** |
| `fintech` | Premium light-blue dashboard look: glassmorphism cards, circular blue-gradient icon badges, optional 3D robot + chart widgets, bottom blue banner. | **Always runs.** |

**Content completion (for `slide` / `fintech`):** these styles complete your content into a **full, information-rich slide** — every main point gets a bold label **plus** a 2-line supporting description, sparse input is intelligently expanded into a sensible slide, and the prompt explicitly demands that **all** text be rendered in full (never dropped or abbreviated). It stays legible (not a wall of tiny text) and never fabricates fake statistics. See [`docs/styles.md`](./docs/styles.md) for a full reference.

> `generate_image` and the CLI `gen` accept `style` values `auto`, `slide`, and `fintech`. `generate_slide_deck` defaults to `slide`.

Use `--no-enhance` in the CLI or `enhance=False` in MCP to skip text-model expansion. Slide styles and brand options still use the offline layout template. For fixed copy, spell out the exact text, numbers, and model codes in the prompt and list any elements to exclude.

```bash
uv run cgimg gen 'Product poster with the exact headline "Spring sale", exact price "$149", and model "XR-17". Omit badges and slogans.' --no-enhance
```

## Reasoning effort (`thinking`)

ChatGPT's web UI has an "Intelligence" selector that makes the image model reason more before drawing. `generate_image`, the deck tools, and the CLI expose the same via `thinking`:

| `thinking` | Effect |
|------------|--------|
| `auto` (default for `generate_image` / `gen`) | Sends no preference — ChatGPT's own default (fast). |
| `standard` | Light reasoning. |
| `extended` | More reasoning. |
| `max` (default for the deck tools and CLI `deck` / `branded` / `styled`) | Highest reasoning effort. |

The web adapter sends an explicit selection as `thinking_effort`. To try a higher effort for a single image with Vietnamese copy, use `--thinking max` in the CLI or `thinking="max"` in MCP and check the rendered text.

## CLI usage

```bash
# 1. Log in (two-step, see Install above)
uv run cgimg login
uv run cgimg login --callback "<paste callback URL>"

# Multiple accounts (auto-rotation): repeat the login for EACH account. To add a
# DIFFERENT account, sign out of chatgpt.com first or use an incognito/private
# window (login captures whichever account is signed in). Then:
uv run cgimg accounts                    # list accounts with live remaining quota
uv run cgimg logout you@example.com      # remove one (by email or user_id)
uv run cgimg logout --all                # remove every account
uv run cgimg models                      # chat models usable as --model (newest/default marked)
#   The pool auto-rotates: it drains one account, then moves to the next. A deck
#   bigger than your total quota stops and returns a PARTIAL deck + reset time.
#   Note: rotating many accounts raises ban-detection risk - use throwaway accounts.

# 2. Generate image(s). Add --no-enhance to skip text-model expansion.
uv run cgimg gen "a serene mountain lake at dawn" --aspect 16:9 --n 1 --out out
uv run cgimg gen "AI agents for customer support" --style slide      # clean editorial slide
uv run cgimg gen "real-time fraud detection" --style fintech         # light-blue dashboard slide
uv run cgimg gen "ai agent" --aspect 1:1 --no-enhance                # send prompt verbatim
uv run cgimg gen "Trí tuệ nhân tạo cho doanh nghiệp" --thinking max
uv run cgimg gen "Chuyển đổi số" --model gpt-6 --thinking max --no-enhance  # newer orchestrating model, prompt verbatim
uv run cgimg gen "RAG pipeline" --style slide --accent "#10B981" --reserve-corner top-left  # brand color + clear corner for a logo

# 3. Generate a multi-slide deck (one image per prompt; slides saved s01.png, s02.png...)
uv run cgimg deck --prompts "Intro" "How it works" "Pricing" --style slide --out deck.pptx
uv run cgimg deck --prompts-file slides.txt --thinking max --accent "#10B981" --reserve-corner top-left
#   --prompts-file: one prompt per line (blank lines and lines starting with # are skipped)
#   --no-enhance + --style: applies the slide look via a concise offline template (good for dense Vietnamese text)

# 4. Build a deck from existing images
uv run cgimg ppt img1.png img2.png --out deck.pptx --aspect 16:9

# 5. Branded deck — slides in your brand colors with your logo composited on each
uv run cgimg branded logo.png \
  --prompts "What is RAG?" "RAG pipeline" "Benefits" \
  --out deck.pptx --position top-left --scale 0.15

# 6. Styled deck — match a reference image's design (its text/content is NOT copied)
uv run cgimg styled reference-slide.png \
  --prompts "Intro" "How it works" "Pricing" \
  --out deck.pptx
```

`gen` and `deck` accept `--accent <hex>` (forces a brand color) and `--reserve-corner <pos>` (keeps a corner clear for a logo you add later; the model draws no logo/text there). `branded` and `styled` also accept `--aspect` and `--out-dir` (default `out`). They print the deck path and each generated image path.

`deck`, `branded`, and `styled` exit with `0` when they write a complete or partial deck. A partial deck reports the original missing slide numbers on stderr when available. If quota runs out before any slide is ready, the commands now exit with `1` and preserve any existing deck. Automation should use the result of the current run and avoid automatic retries based on this exit code alone.

## Aspect ratios

For single-image CLI and MCP calls, choose `16:9`, `1:1`, `3:4`, `9:16`, `4:3`, `3:2`, or `2:3`
to set the web composition. A custom `WxH`, such as `--aspect 2048x1024`, selects
the closest of these ratios. The web backend determines the native pixels.
The sample `16:9` slides in this repository measure `1672x941`.

By default, CLI and MCP save the native image. For static generation and editing
with an explicit `WxH`, the HTTP gateway scales the image proportionally to
fill the requested dimensions and takes a centered crop when the aspect ratios differ.

Generating or assembling PPTX slides supports `16:9`, `1:1`, `3:4`, and `9:16`.
PPTX output is full-bleed. Match the image aspect to the slide aspect to keep the
original proportions.

## Local AI super-resolution

Double the width and height of an existing image, or enable the same processing
when generating images or decks. The offline command writes a new PNG.

```bash
uv run cgimg upscale photo.jpg --out photo-2x.png
uv run cgimg gen "A mountain lake at sunrise" --aspect 16:9 --upscale
```

The image and deck generation tools accept `upscale=True` over MCP. On the HTTP
generation and edit endpoints, requesting an exact size such as `3840x2160`
automatically uses Real-ESRGAN when the source content needs enlarging to fit
the canvas. With a ratio or `auto`, the gateway returns the native dimensions
by default. Set `upscale=true` to double them, or `upscale=false` to disable AI
upscaling for one request. Super-resolution supports static images with an
output limit of 20 megapixels.

The 4.9 MB Real-ESRGAN general x4v3 weights ship with the project. ONNX Runtime
runs on CPU in overlapping tiles, each reduced from the model's native 4x
output to 2x. Transparency is resized separately. Processing happens locally
and uses no additional ChatGPT quota.

## How it works

- Vendors [chatgpt2api](https://github.com/basketikun/chatgpt2api)'s proven OAuth + image backend (under `src/cgimg/_vendor/`).
- Stores a single account token locally at `%APPDATA%\cgimg\auth.json` (Windows) or `~/.config/cgimg/auth.json` (Linux/macOS). It is **never committed**.
- Auto-refreshes the access token via the stored `refresh_token` when it expires.

## Examples

Showcase slides generated by this server live in [`examples/sample-slides/`](./examples/sample-slides/) — a mix of `slide`/`fintech` styles, dense multi-task slides, custom layouts, and tables.

## Troubleshooting

| Symptom | Cause / Fix |
|---------|-------------|
| `not logged in` | Run `uv run cgimg login` (two steps). |
| Token expired / auth errors | Re-run the login flow. |
| Generation is slow (~30–90s per image) | Normal — it polls ChatGPT until the image is ready. |
| Prompt rejected / blocked | ChatGPT's content moderation refused it. Adjust the prompt and retry — refusals are often transient (`styled_deck` auto-retries up to 3×). |
| Text in the image looks imperfect on a very dense slide | Image models can garble small text when a slide is packed. Reduce the content or split into more slides. |
| Image dims aren't exactly what you asked | Expected — ChatGPT honors the ratio and normalizes to its native size. |
| `cgimg accounts` shows "probe failed", or accounts suddenly 401 | OpenAI revoked the session, often after heavy/rapid checks (each `accounts`/probe = 3 backend calls). This is **not** a rate-limit - waiting won't help and force-refresh can't recover it. Re-run `cgimg login` for that account, and probe sparingly. |

## Attribution & License

This project vendors code from:

- [**chatgpt2api**](https://github.com/basketikun/chatgpt2api) — Copyright (c) 2026 kunkun, MIT License. Powers the OAuth + image backend. Vendored under `src/cgimg/_vendor/`.

Vendored files retain their original behavior. See [`NOTICE`](./NOTICE) for details.
