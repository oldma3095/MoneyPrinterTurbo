# Google Flow (Web) Video Generation Setup on Linux

MoneyPrinterTurbo supports generating AI video clips directly on the official **Google Flow** web app (`https://labs.google/fx/tools/flow`) using the local **`agy` (Antigravity CLI)** and the **`chrome-devtools` MCP server** (`chrome-devtools-mcp`) driving a real headless Chrome browser.

> [!IMPORTANT]
> Google Flow requires an authenticated Google account session and consumes Google AI subscription credits per generated clip. Automation never bypasses sign-in, 2FA, or CAPTCHA checks: if your session expires or verification is triggered, MoneyPrinterTurbo aborts cleanly and asks you to refresh login in the persistent Chrome profile.

---

## Prerequisites

1. **Linux host** with `agy` CLI installed and signed in (`agy --version` and `agy --output-format json --disable-slash-commands --print="Reply with OK"` succeed).
2. **Node.js 20+** (Node 22 recommended) for `npx chrome-devtools-mcp@latest`.
   - If multiple Node versions are installed on the server (for example `/www/server/nodejs/v22.18.0/bin`), ensure the Node 20+/22+ `npx` binary is used.
3. **Google Chrome** (or Chromium) installed on the Linux host.

---

## Step 1: Install Google Chrome on Linux (Ubuntu/Debian)

```bash
wget -qO /tmp/google-chrome-stable.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt-get update
sudo apt-get install -y /tmp/google-chrome-stable.deb
google-chrome --version
```

---

## Step 2: Bootstrap a Persistent Signed-In Chrome Profile (One-Time Login)

Choose a dedicated Chrome profile directory (separate from any personal desktop Chrome session):

```bash
mkdir -p ~/.config/moneyprinter-google-flow-chrome
```

Sign in to Google Flow once using that `--user-data-dir`:

- **Option A — SSH with X11 forwarding or VNC / desktop session**:
  ```bash
  google-chrome \
    --user-data-dir="$HOME/.config/moneyprinter-google-flow-chrome" \
    "https://labs.google/fx/tools/flow"
  ```
  Sign in to your Google account, open Google Flow, and confirm you can manually generate a test video. Then close Chrome cleanly so cookies/session files flush to disk.

- **Option B — Remote debugging tunnel from a local machine**:
  Start Chrome with `--remote-debugging-port=9222 --user-data-dir=...`, forward port 9222 over SSH, or copy an already signed-in Linux Chrome profile directory to `~/.config/moneyprinter-google-flow-chrome`.

---

## Step 3: Register `chrome-devtools-mcp` in `agy`

Configure `chrome-devtools-mcp` as an MCP server in `agy` pointing to your persistent Chrome profile in headless mode (`--headless`, `--isolated=false`, `--user-data-dir=...`):

```bash
agy mcp add chrome-devtools -- \
  npx -y chrome-devtools-mcp@latest \
  --headless \
  --isolated=false \
  --user-data-dir="$HOME/.config/moneyprinter-google-flow-chrome" \
  --viewport=1280x720
```

Notes:
- If you run inside a container or environment where the Chrome sandbox cannot initialize, append `--chrome-arg='--no-sandbox'` and `--chrome-arg='--disable-setuid-sandbox'`.
- If Chrome is installed at a non-standard path, pass `--executablePath=/path/to/chrome`.
- If the default `PATH` uses an older Node.js version (e.g. Node 18), point to the Node 22 `npx` path explicitly (e.g. `/www/server/nodejs/v22.18.0/bin/npx`) and set `--env npm_config_cache=/tmp/npm-cache` if the system npm cache is root-owned.
- Verify registration:
  ```bash
  agy mcp list
  ```

---

## Step 4: Configure MoneyPrinterTurbo (`config.toml` or WebUI Settings)

In `config.toml` under `[app]`:

```toml
video_source = "google_flow"

google_flow_url = "https://labs.google/fx/tools/flow"
google_flow_cli_path = ""        # Optional; empty inherits agy_cli_path or resolves `agy` from PATH
google_flow_model = ""           # Optional web UI model preference, e.g. "Veo 3.1 Fast"
google_flow_prompt_template = "" # Optional template using "{term}"
google_flow_download_dir = ""    # Optional Chrome download directory for diff discovery
google_flow_timeout = 600        # Per-clip timeout in seconds
```

Or configure the same fields in **WebUI → Settings → Material Sources → AI Video → Google Flow (Web)**.

---

## Step 5: Running via WebUI or CLI

- **WebUI**: Choose **AI Video → Google Flow (Web)**, confirm the credit usage checkbox, and start generation. Only `16:9` and `9:16` aspect ratios are supported.
- **CLI**:
  ```bash
  python cli.py \
    --video-subject "A tranquil sunrise over misty mountains" \
    --video-source google_flow \
    --video-aspect 9:16 \
    --confirm-google-flow-charge
  ```

---

## Concurrency & Troubleshooting

- **Profile locking**: MoneyPrinterTurbo serializes Google Flow browser generations across threads and worker processes via `storage/cache/google_flow.lock` so concurrent tasks never corrupt the shared Chrome `--user-data-dir`.
- **Login expired / CAPTCHA**: If `google_flow` fails with `Google Flow requires manual action`, re-open Chrome with `--user-data-dir="$HOME/.config/moneyprinter-google-flow-chrome"`, sign back into `https://labs.google/fx/tools/flow`, close Chrome, and retry.
- **Timeouts**: Video rendering on Google Flow can take 1–5 minutes per clip; increase `google_flow_timeout` (default `600` seconds) if you use slower quality models.
- **Non-interactive permissions**: MoneyPrinterTurbo invokes `agy` with `--dangerously-skip-permissions` for `google_flow` and `agy_image` so MCP/tool calls run headlessly without blocking on interactive prompts.
