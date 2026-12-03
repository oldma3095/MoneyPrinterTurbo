# Design: OpenCode Go, Custom OpenAI, Local `agy` (LLM & Nano Banana Image), and Google Flow Web Video

- **Date**: 2026-12-03
- **Status**: Approved approach (Approach 1); ready for implementation planning and execution on the target Linux server
- **Repo**: `MoneyPrinterTurbo` (user fork: `oldma3095/MoneyPrinterTurbo`)

---

## 1. Intent & Why

Extend this forked `MoneyPrinterTurbo` repository with three new provider capabilities while keeping **all existing functionality, config keys, WebUI workflows, CLI flags, HTTP APIs, and tests working without regression**:

1. **LLM Providers**: Add `OpenCode Go`, `Custom OpenAI-Compatible (Custom URL + Key)`, and `Local agy` (Antigravity CLI).
2. **AI Video Generation**: Add `Google Flow (Web)` — driven on Linux by local `agy` CLI + installed `chrome-devtools` plugin (`chrome-devtools-mcp`) operating a real headless Chrome browser on the official Google Flow web app.
3. **AI Image Generation**: Add `Local agy (Nano Banana)` — calling local `agy` CLI to invoke its built-in Nano Banana image generation capability and feeding generated images into the existing image-to-video clip pipeline.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Keep every existing LLM provider, stock video source, AI video source, AI image source, TTS, subtitle, and rendering flow 100% intact.
- Follow existing `MoneyPrinterTurbo` conventions (`LLM_PROVIDER_REGISTRY`, `VIDEO_SOURCE_GROUPS`, `settings_providers.py`, on-demand material generation stopping as soon as `audio_duration` is covered, `config.example.toml`, i18n, and unit/WebUI tests).
- Share one clean `agy` CLI runner module across all three `agy`-backed features (`agy` LLM, `agy_image`, `google_flow`) so CLI flags, timeout handling, UTF-8 decoding, JSON parsing, and error sanitization live in one place.
- Provide clear Linux setup documentation for running headless Chrome + `chrome-devtools` plugin with a persistent logged-in Google profile.

### Non-Goals
- Do not modify or remove any existing provider or sponsor integration.
- Do not build CAPTCHA solvers, anti-bot bypasses, or credential stealers for Google Flow.
- Do not introduce heavy browser automation Python dependencies (e.g., Playwright/Selenium) since Google Flow runs through the user's installed `chrome-devtools` plugin via `agy`.
- Do not break secondary locale tests (`test/services/test_webui_i18n.py`).

### Anti-Goals
- Duplicating subprocess invocation / JSON parsing / timeout coercion logic across `llm.py` and `material.py`.
- Submitting extra image/video generations beyond what `audio_duration` requires (must preserve the on-demand `total_duration >= required_duration` stop condition).
- Leaving silent or cryptic failures when `agy` is missing, unauthenticated, timed out, or when Google Flow needs manual login/verification.

---

## 3. Constraints

1. **Real Execution Environment**: Target production runtime is a **Linux server** (where `agy` CLI, Chrome/Chromium, and `chrome-devtools` plugin are installed and logged in). The Windows dev machine used during brainstorming did not have `agy` installed in `PATH`, so the builder on the Linux server **must inspect `agy --help` and verify exact CLI flags** before finalizing subprocess arguments.
2. **Google Flow Authentication & Verification**: Google Flow (`https://labs.google/fx/tools/flow`) requires an authenticated Google account session. Automation must rely on a persistent logged-in Chrome profile (`user-data-dir` configured in `chrome-devtools-mcp`). If login expires or a CAPTCHA/anti-bot prompt appears, `google_flow` must abort cleanly with an actionable error telling the user to refresh login in the browser profile — never attempt to bypass verification.
3. **Non-Interactive Tool Permissions**:
   - `agy` LLM (text only) does not need write/browser tools.
   - `agy_image` (Nano Banana) and `google_flow` (Chrome DevTools MCP) require `agy` to execute tools non-interactively (e.g., `--dangerously-skip-permissions` or `"toolPermission": "always-proceed"` in `~/.gemini/antigravity-cli/settings.json`).
4. **Backward Compatibility**: All existing `config.toml` files, task snapshots, CLI options, and test suites must continue passing.

---

## 4. Approaches Considered

### Approach 1: Shared `agy_cli` Base Module + Dedicated Feature Adapters *(Selected)*
- Create `app/services/agy_cli.py` for `agy` binary discovery, timeout coercion, headless invocation (`agy -p --output-format json`), JSON/text response extraction, and error sanitization.
- Register `opencode_go`, `custom_openai`, and `agy` in `app/models/llm_provider.py`, adding an `adapter == "agy"` branch in `app/services/llm.py` (modeled after `claude_code`).
- Create `app/services/agy_image.py` for Nano Banana image generation via `agy_cli`, plugged into `_download_videos_openai_image_on_demand` in `app/services/material.py`.
- Create `app/services/google_flow.py` for web Google Flow video generation via `agy_cli` + `chrome-devtools` plugin, plugged into an on-demand loop in `app/services/material.py`.
- **Trade-offs**: Adds 3 focused modules; keeps `llm.py` and the already large `material.py` (3700+ lines) clean, avoids duplicating subprocess logic, and makes unit testing straightforward via mocked subprocess calls.

### Approach 2: Inline `agy` Subprocess Calls in `llm.py` and `material.py` *(Rejected)*
- Fewer files, but duplicates CLI flag handling, timeout parsing, UTF-8 encoding, JSON parsing, and error redaction in 3 places and bloats `material.py` further.

### Google Flow Driver Considered Earlier (Resolved by User)
- **Route 1 (Selected)**: `agy` CLI + installed `chrome-devtools` plugin (`chrome-devtools-mcp`) driving headless Chrome semantically via snapshots. Resilient to minor DOM updates and matches the user's intended Linux plugin setup.
- **Route 2 (Rejected)**: Direct Python Playwright/CDP script with hardcoded selectors.

---

## 5. Detailed Design

### 5.1 Shared Module: `app/services/agy_cli.py`

Responsibilities:
- `DEFAULT_TIMEOUT = 300.0`
- `resolve_cli_path(configured_path: str | None) -> str`:
  - Defaults to `"agy"` if empty; resolves via `shutil.which(...)` or `os.path.isfile(...)`.
  - Raises `AgyCLIError` with clear installation / config hint if missing.
- `is_cli_available(configured_path: str | None) -> bool`:
  - Non-throwing local check for `webui/settings_providers.py` (no network/subprocess call).
- `coerce_timeout(value, config_key: str, default: float = DEFAULT_TIMEOUT) -> float`:
  - Rejects `bool`, `nan`, `inf`, `<= 0` (matching `coerce_claude_code_timeout` semantics).
- `run_headless(prompt: str, *, cli_path: str | None = None, model: str = "", timeout: float = DEFAULT_TIMEOUT, cwd: str | None = None, allow_tools: bool = False, extra_args: tuple[str, ...] = ()) -> AgyCLIResult`:
  - Invokes `[resolved_cli, "-p", "--output-format", "json", ...]` with `input=prompt` via stdin (safe for multiline prompts across Linux/Windows), `encoding="utf-8"`, `errors="replace"`.
  - When `model` is non-empty, passes `--model <model>`.
  - When `allow_tools=True`, passes the verified non-interactive permission flag (e.g., `--dangerously-skip-permissions`, to be verified against `agy --help` on the Linux server).
  - Parses JSON envelope (supporting `response` / `result` / `text` / `structured_output` fields and error status fields) with graceful fallback to plain stdout when valid, or raises `AgyCLIError` with sanitized stderr/stdout snippet on failure or timeout.
  - Note: Verify exact `agy -p` flags on the Linux server first (e.g., whether `-p` takes stdin or requires `-p ""` / positional prompt, and whether a flag exists to disable tools for text-only LLM mode).

---

### 5.2 Feature 1: LLM Providers

Files:
- `app/models/llm_provider.py`
- `app/services/llm.py`
- `webui/settings_providers.py`
- `config.example.toml`
- `webui/i18n/zh.json`, `webui/i18n/en.json` (+ `test/services/test_webui_i18n.py` `ENGLISH_FALLBACK_KEYS`)

Registry additions in `LLM_PROVIDER_REGISTRY`:
1. **`opencode_go`**
   - `provider_id`: `"opencode_go"`
   - `default_label`: `"OpenCode Go"`
   - `adapter`: `"openai_compatible"`
   - `default_base_url`: `"https://opencode.ai/zen/go/v1"`
   - `default_model`: `"deepseek-v4-pro"`
   - `api_key_url`: `"https://opencode.ai/"`
   - `model_docs_url`: `"https://opencode.ai/docs/"`
   - Config keys (auto-derived): `opencode_go_api_key`, `opencode_go_base_url`, `opencode_go_model_name`.

2. **`custom_openai`** (自定义 URL 和 Key)
   - `provider_id`: `"custom_openai"`
   - `default_label`: `"Custom OpenAI-Compatible"` (zh: `"自定义 URL 和 Key（OpenAI 兼容）"`)
   - `adapter`: `"openai_compatible"`
   - `default_base_url`: `""`
   - `default_model`: `""`
   - `requires_api_key`: `True`
   - `requires_base_url`: `True`
   - `requires_model_name`: `True`
   - Config keys: `custom_openai_api_key`, `custom_openai_base_url`, `custom_openai_model_name`.

3. **`agy`** (本地 agy)
   - `provider_id`: `"agy"`
   - `default_label`: `"Local AGY (Antigravity CLI)"` (zh: `"本地 AGY（Antigravity CLI）"`)
   - `adapter`: `"agy"`
   - `requires_api_key`: `False`, `show_api_key`: `False`
   - `requires_base_url`: `False`, `show_base_url`: `False`
   - `requires_model_name`: `False` (empty = CLI default model)
   - `extra_fields`:
     - `LLMProviderField("cli_path", "AGY CLI Path")`
     - `LLMProviderField("timeout", "Timeout (seconds)", default_value="300")`
   - Config keys: `agy_model_name`, `agy_cli_path`, `agy_timeout`.

Service adapter in `app/services/llm.py`:
- Add `if adapter == "agy":` branch:
  - Coerce `agy_timeout` and clamp by `request_timeout` during `test_connection()`.
  - Execute in an isolated `tempfile.TemporaryDirectory()` (same safety pattern as `claude_code` so project instructions/files don't pollute copywriting).
  - Prepend a concise copywriter instruction (matching `CLAUDE_CODE_SYSTEM_PROMPT` intent) telling `agy` to answer in plain text without invoking tools.
  - Return `_normalize_text_response(result.text, llm_provider)`.

WebUI readiness in `webui/settings_providers.py`:
- In `configured_llm_providers`: handle `provider.provider_id == "agy"` via `agy_cli.is_cli_available(_text(settings.get(provider.config_key("cli_path"))))`.
- Note: `webui/Main.py` automatically renders `extra_fields` and provider tips from `LLM_PROVIDER_REGISTRY` + i18n keys (`llm_provider_label.*`, `llm_provider_tips.*`).

---

### 5.3 Feature 2: AI Image Generation — Local `agy` Calling Nano Banana (`agy_image`)

Files:
- New: `app/services/agy_image.py`
- Update: `app/services/material.py`, `app/services/task.py`, `cli.py`, `webui/Main.py`, `webui/settings_providers.py`, `config.example.toml`, `webui/i18n/zh.json`, `webui/i18n/en.json`

Config keys under `[app]` in `config.example.toml`:
- `agy_image_cli_path = ""` (empty falls back to `agy_cli_path`, then `"agy"`)
- `agy_image_model_name = ""` (optional Nano Banana model preference included in the image generation instruction, e.g. `"nano-banana-2"`, `"nano-banana-pro"`, or empty for default; **never** passed to `agy --model`, which selects the driving chat/agent LLM)
- `agy_image_prompt_template = ""` (optional `{term}` template, same as `openai_image_prompt_template`)
- `agy_image_timeout = 300`

*(Design call — user may override)*: `agy_image` and `google_flow` do **not** inherit the LLM tab's `agy_model_name` for `agy --model` (they let `agy` CLI use its default agent model) so switching copywriting models does not unexpectedly alter image/browser automation behavior.

Generation flow (`app/services/agy_image.py`):
- `is_enabled(app_config=None) -> bool`: checks `agy_cli.is_cli_available(configured_cli_path)`.
- `generate_image(search_term: str, *, video_aspect: VideoAspect, save_dir: str, app_config=None) -> tuple[str, int, int]`:
  1. Prepare a deterministic target file path inside `save_dir` (e.g., `agy-img-<hash>.png`) and a clean working directory (or `save_dir`).
  2. Build a clear prompt instructing `agy` to invoke its built-in Nano Banana image generation tool (`image-generator` / `generate_image`) for the formatted prompt with requested aspect ratio (`9:16`, `16:9`, or `1:1`) and optional `agy_image_model_name` preference, save/copy the resulting image to the exact target path, and report the saved path in JSON.
  3. Run `agy_cli.run_headless(..., allow_tools=True, timeout=timeout)` (without passing `agy_image_model_name` to `--model`).
  4. Verify the output image file exists (check exact target path first; if falling back to an agent-reported path, validate it is a regular image file inside the expected output/temp directory or `agy` image artifact directory — never blindly copy arbitrary host files — and copy atomically into `save_dir`).
  5. Validate with Pillow (`PIL.Image`, enforcing size/pixel bounds matching `OPENAI_IMAGE_MAX_BYTES` / `OPENAI_IMAGE_MAX_PIXELS`) and return `(saved_path, width, height)`.
  6. On failure, raise `AgyImageError` (subclassed or handled so `_download_videos_openai_image_on_demand` persists prior `material_sources` and stops cleanly without runaway retries).

Pipeline wiring:
- `VIDEO_SOURCE_GROUPS["ai_image"]` becomes `("openai_image", "codex_image", "useapi_image", "agy_image")`.
- `app/services/material.py`:
  - Add `generate_images_agy(...) -> List[MaterialInfo]`.
  - Include `"agy_image"` in `if source in {"openai_image", "codex_image", "useapi_image", "agy_image"}:` inside `download_videos(...)`, passing `image_generator=generate_images_agy, provider="agy_image"`.
  - Reuses `_download_videos_openai_image_on_demand` + `render_image_zoom_video` (supports `image_motion` zoom/static automatically!).
- `app/services/task.py`:
  - Add `"agy_image"` to `_SUPPORTED_VIDEO_SOURCES` and preflight check (`agy_image.is_enabled()`).
- `cli.py`:
  - Add `"agy_image"` to supported video sources list.
- `webui/Main.py` & `webui/settings_providers.py`:
  - Add `"agy_image"` label, settings panel (CLI path override, optional Nano Banana model hint, prompt template, timeout), readiness check, and include `"agy_image"` wherever image sources are recognized (e.g., `image_motion` UI visibility).

---

### 5.4 Feature 3: AI Video Generation — Google Flow Web (`google_flow`)

Files:
- New: `app/services/google_flow.py`
- New docs: `docs/google-flow-web.md` (Linux Chrome + `chrome-devtools` plugin installation, persistent login profile bootstrap, troubleshooting)
- Update: `app/services/material.py`, `app/services/task.py`, `cli.py`, `webui/Main.py`, `webui/settings_providers.py`, `config.example.toml`, `webui/i18n/zh.json`, `webui/i18n/en.json`

Config keys under `[app]` in `config.example.toml`:
- `google_flow_url = "https://labs.google/fx/tools/flow"`
- `google_flow_cli_path = ""` (empty falls back to `agy_cli_path`, then `"agy"`)
- `google_flow_model = ""` (optional web UI model preference, e.g. `"Veo 3.1 Fast"`, `"Veo 3.1 Quality"`, or empty for page default)
- `google_flow_prompt_template = ""` (optional `{term}` prompt template)
- `google_flow_download_dir = ""` (optional directory where headless Chrome downloads files; defaults to a task-scoped staging folder or OS default `~/Downloads` diff scan)
- `google_flow_timeout = 600` (per-clip timeout in seconds; web video generation typically takes 1–5 minutes)

Generation flow (`app/services/google_flow.py`):
- **Concurrency & Chrome profile serialization *(Design call)***: Because `chrome-devtools-mcp` shares a single persistent Chrome `--user-data-dir` (and potentially a shared download folder) while `MoneyPrinterTurbo` defaults to `max_concurrent_tasks = 5` across threaded and Redis workers, wrap each `generate_video(...)` call in a cross-process `FileLock` (reusing `filelock`, already a project dependency used in `app/services/material.py`) stored under `storage/cache/google_flow.lock` with timeout bound to `google_flow_timeout`. This prevents Chrome profile lock collisions and download-folder races without extra dependencies.
- **Credit / charge confirmation gate *(Design call — user may override)***: Consistent with every other provider in `VIDEO_SOURCE_GROUPS["ai_video"]` (especially `useapi` Google Flow, since Google Flow consumes Google AI subscription credits), add an explicit confirmation checkbox in WebUI and `--confirm-google-flow-charge` in `cli.py` (including batch manifests).
- `is_enabled(app_config=None) -> bool`: checks `agy_cli.is_cli_available(configured_cli_path)` and valid `google_flow_url`.
- `check_aspect(video_aspect: VideoAspect)`: Google Flow web supports `16:9` and `9:16` (warn/reject `1:1` cleanly at preflight if Google Flow does not offer 1:1, matching `useapi` Google Flow behavior).
- `generate_video(search_term: str, *, video_aspect: VideoAspect, output_dir: str, app_config=None) -> MaterialInfo`:
  1. Acquire the cross-process `FileLock`, then snapshot existing video files in `google_flow_download_dir` (if configured) before invoking `agy`.
  2. Build a structured, strict automation prompt instructing `agy` to use the installed `chrome-devtools` MCP tools (`new_page`/`list_pages`, `navigate_page`, `take_snapshot`, `click`, `fill`, `wait_for`, `evaluate_script`):
     - Open/reuse the Google Flow URL (`google_flow_url`).
     - Immediately check if the page requires Google sign-in, 2FA, CAPTCHA, or shows an access/region block — if so, **stop immediately** and return JSON `{"status": "blocked", "reason": "..."}` without attempting any bypass.
     - Start or use a project, select Text-to-Video, set aspect ratio (`16:9` landscape or `9:16` portrait) and model preference (if configured), enter the prompt, and submit generation.
     - Wait until the generated video finishes rendering, download the resulting `.mp4` (or fetch its authenticated media URL from within the browser session / Chrome download folder), move/save it to the exact target path `output_path` inside `output_dir`, and return JSON `{"status": "ok", "file_path": "<path>"}`.
  3. Execute `agy_cli.run_headless(..., allow_tools=True, timeout=timeout)` (using CLI default agent model, not `agy_model_name`).
  4. Locate and verify the saved `.mp4` file (check `output_path`, or verify any reported/downloaded `.mp4` is confined within `output_dir` or `google_flow_download_dir` before moving into `output_dir`).
  5. Probe real duration and dimensions via `video._open_video_clip_quietly` / `VideoFileClip` (matching `jalapeno` / `infistar` validation so `material_sources` and covered duration are accurate).
  6. Return `MaterialInfo(provider="google_flow", url=saved_path, duration=actual_duration, source_info=...)`.

Pipeline wiring:
- `VIDEO_SOURCE_GROUPS["ai_video"]`: append `"google_flow"`.
- `app/services/material.py`:
  - Add `_download_videos_google_flow_on_demand(...)`: iterates `search_terms` sequentially, generates one clip at a time, checks `covered >= required`, persists `material_sources` in `finally`, and stops immediately on blocked/login/error states so subsequent clips aren't wasted.
  - Dispatch `if source == "google_flow":` in `download_videos(...)`.
- `app/services/task.py`:
  - Add `"google_flow"` to `_SUPPORTED_VIDEO_SOURCES`, preflight check (`google_flow.is_enabled()` + `check_aspect`), and clean error propagation (`GoogleFlowError`).
- `cli.py`:
  - Add `"google_flow"` to supported video sources list.
- `webui/Main.py` & `webui/settings_providers.py`:
  - Add `"google_flow"` label, settings panel (URL, optional model preference, CLI path override, download dir, prompt template, timeout, plus Linux Chrome DevTools setup caption), and readiness check.

---

## 6. Linux Environment Setup Summary (to document in `docs/google-flow-web.md`)

On the Linux server:
1. Install Google Chrome / Chromium (with required headless libraries).
2. Install Node.js (`npx`) and configure the `chrome-devtools` plugin / `chrome-devtools-mcp` in `agy` with a persistent `--user-data-dir` (e.g., `~/.config/moneyprinter-google-flow-chrome`) and `--headless=new` (once logged in).
3. **One-time login bootstrap**: Launch Chrome once with the same `--user-data-dir` (via X11 forwarding, VNC, or copying a signed-in Chrome profile directory) and log in to Google Flow (`https://labs.google/fx/tools/flow`), confirming a test video can be generated manually.
4. Configure headless mode in `chrome-devtools-mcp` args (`--headless`, `--user-data-dir=...`, `--isolated=false` or equivalent verified flag in `npx chrome-devtools-mcp@latest --help`).
5. Ensure `agy` is logged in (`agy` auth check) and verify `agy -p` works non-interactively.

---

## 7. Verification Plan (for Builder on Linux Server)

1. **Unit & Regression Tests** (must all pass):
   - New tests:
     - `test/services/test_agy_cli.py` (CLI lookup, timeout validation, JSON/text parsing, error redaction, timeout exception)
     - `test/services/test_llm_new_providers.py` (`opencode_go`, `custom_openai`, `agy` adapter, `test_connection`, `settings_providers`)
     - `test/services/test_agy_image.py` (prompt templating, file discovery, Pillow validation, on-demand stop condition)
     - `test/services/test_google_flow.py` (preflight aspect check, blocked/login error propagation, mp4 verification, on-demand stop condition)
   - Existing tests to run & keep green:
     - `test/services/test_webui_i18n.py` (remember to update `ENGLISH_FALLBACK_KEYS` for new zh/en-only keys!)
     - `test/services/test_webui_llm_settings.py` (check and update any `ai_video` / provider options list assertions)
     - `test/services/test_task.py`
     - Existing `material` / `llm` / `webui` provider tests.
2. **Real Linux Server Smoke Tests**:
   - Verify `agy --help` flags and run `test_connection()` with `llm_provider = "agy"`.
   - Test `opencode_go` and `custom_openai` via WebUI Settings ("Test Connection").
   - Run a 1-clip generation with `agy_image` to confirm Nano Banana outputs a valid PNG and renders to MP4.
   - Run a 1-clip generation with `google_flow` against the logged-in Linux Chrome DevTools setup to confirm end-to-end download and MP4 validation.

---

## 8. What's Left to the Builder (on the Linux Server)

- Inspect the installed `agy --help` and `npx chrome-devtools-mcp@latest --help` on the real Linux server to confirm exact CLI flag names (`-p`, `--model`, `--output-format`, `--dangerously-skip-permissions`, stdin handling, and tool-disabling flag if available for text-only LLM mode).
- Confirm the exact JSON field names returned by `agy -p --output-format json` on that installed version and align `agy_cli.py` parser accordingly.
- Confirm whether `google_flow` should reject `1:1` aspect or fallback/crop (default proposal in this doc: reject `1:1` at preflight just like `useapi` Google Flow).
- Decide exact placement order of new providers in `LLM_PROVIDER_REGISTRY` (suggested: `opencode_go` under aggregators/platforms, `custom_openai` and `agy` under local/generic gateways next to `ollama` and `claude_code`).
