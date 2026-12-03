# Session Handoff: Continue Implementation on Linux SSH Server

- **Date**: 2026-12-03
- **Branch**: `main` (fork: `https://github.com/oldma3095/MoneyPrinterTurbo.git`)
- **Design Spec**: `docs/plans/2026-12-03-opencode-agy-google-flow-design.md`

---

## 1. Conversation Summary & Confirmed Decisions

In the previous brainstorming session (on Windows), the user requested three additions to this forked `MoneyPrinterTurbo` repository while guaranteeing all existing functionality remains intact:

1. **LLM Providers**: Add `OpenCode Go`, `Custom URL & Key (OpenAI-compatible)`, and `Local AGY`.
2. **AI Video Generation**: Add `Google Flow (Web)` using Linux Chrome DevTools plugin controlling a headless browser to generate videos on the real Google Flow web page.
3. **AI Image Generation**: Add `Local AGY` invoking Nano Banana.

### User-Confirmed Choices
- **What "Local AGY" means**: **Option A** — locally installed and authenticated `agy` CLI (Antigravity CLI), invoked via subprocess (similar to existing `claude_code` provider in `app/services/llm.py`).
- **How Google Flow Web is automated**: **Route 1** — local `agy` CLI using the installed `chrome-devtools` plugin (`chrome-devtools-mcp`) + persistent Chrome profile (rather than a raw Python Playwright/CDP selector script).
- **Code architecture**: **Approach 1** — shared `app/services/agy_cli.py` base module + `app/services/agy_image.py` + `app/services/google_flow.py` + registry/UI/CLI/i18n/tests wiring.

### Codebase Recon Already Completed
- LLM providers are centrally declared in `app/models/llm_provider.py` (`LLM_PROVIDER_REGISTRY`) and executed in `app/services/llm.py`. `webui/Main.py` automatically renders `extra_fields` and provider tips from i18n keys.
- `webui/settings_providers.py` computes local readiness (`configured_llm_providers` & `configured_material_providers`) without making network calls.
- Material sources are grouped in `VIDEO_SOURCE_GROUPS` in `webui/Main.py`, validated in `app/services/task.py` (`_SUPPORTED_VIDEO_SOURCES` + preflight) and `cli.py`, and dispatched in `app/services/material.py` (`download_videos`).
- AI image sources (`openai_image`, `codex_image`, `useapi_image`) share `_download_videos_openai_image_on_demand` + `render_image_zoom_video` in `app/services/material.py`.
- `test/services/test_webui_i18n.py` enforces translation parity across secondary locales unless zh/en-only keys are listed in `ENGLISH_FALLBACK_KEYS`.

---

## 2. Immediate Next Steps on the Linux SSH Server

When resuming in the SSH server window:

1. **Pull latest commit**:
   ```bash
   git pull origin main
   ```
2. **Read the approved design spec**:
   - `docs/plans/2026-12-03-opencode-agy-google-flow-design.md`
3. **Probe real Linux runtime before writing code** (30 seconds):
   ```bash
   agy --help
   agy -p "Reply with exactly: OK" --output-format json
   which google-chrome chromium chromium-browser || true
   npx chrome-devtools-mcp@latest --help || true
   ```
   Confirm exact `agy` flags (stdin vs `-p` arg, `--model`, `--output-format json` payload schema, `--dangerously-skip-permissions`, tool-disabling flag if any) and confirm `chrome-devtools` plugin status in `agy`.
4. **Write implementation plan & execute in order**:
   - **Phase 1**: `app/services/agy_cli.py` + LLM providers (`opencode_go`, `custom_openai`, `agy`) + WebUI/config/i18n + tests.
   - **Phase 2**: `app/services/agy_image.py` (`agy_image` Nano Banana) + `material.py` / `task.py` / `cli.py` / WebUI / i18n + tests.
   - **Phase 3**: `app/services/google_flow.py` (`google_flow` via `agy` + `chrome-devtools` plugin) + `docs/google-flow-web.md` + `material.py` / `task.py` / `cli.py` / WebUI / i18n + tests.
   - **Phase 4**: Full `pytest` verification + live smoke tests on this Linux server.

---

## 3. Suggested Prompt for the SSH Window

You can paste the following message directly in your Linux SSH agent session to continue seamlessly:

> 请先阅读 `docs/plans/2026-12-03-ssh-session-handoff.md` 和已确认的设计文档 `docs/plans/2026-12-03-opencode-agy-google-flow-design.md`。
> 先检查当前 Linux 服务器上 `agy --help`、`agy -p --output-format json`、Chrome 及 `chrome-devtools` 插件的实际环境参数，然后直接基于该设计文档制定实现计划并按阶段落地编码与验证。
