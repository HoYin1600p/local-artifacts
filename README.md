# local-artifacts

Self-hosted interactive HTML artifact server with **disk-backed media/fullscreen lightbox**, a **zero-LLM push bridge**, and **auto-pickup hooks** for **Antigravity (Desktop App, CLI, IDE)**, **Hermes**, and **Codex**.

Agents publish rich, mobile-friendly HTML artifacts (dashboards, forms, approval checklists, charts, diagrams, image/video galleries) over HTTPS, and user submissions push directly into a local `session_inbox` (with zero-token hook pickup and optional live CLI wakes) over an outbound WebSocket bridge — **zero background polling and zero idle LLM token burn** (agent turns still execute normally when woken by a submission or deferred pickup).

## Architecture

```mermaid
flowchart LR
    subgraph Browser["Phone / Desktop Browser"]
        UI["Host Shell (Hub / SSE)"]
        Frame["Sandboxed iframe (srcdoc, null origin)"]
        UI <-->|"postMessage + nonces"| Frame
    end

    subgraph Server["Self-Hosted Server (127.0.0.1:8195)"]
        TS["tailscale serve (HTTPS, zero Funnel)"]
        API["FastAPI + SSE + WS Hub"]
        DB["SQLite WAL (outbox + state + leases)"]
        TS --> API
        API <--> DB
    end

    subgraph Client["Workstation (Outbound WS only)"]
        Bridge["local-artifacts-bridge (OS service)"]
        Ledger["Local SQLite Ledger + session_inbox"]
        Hook["local-artifacts-hook (auto-pickup)"]
        Harnesses["Antigravity / Hermes / Codex"]
        MCP["local-artifacts-mcp / CLI"]
        Bridge <--> Ledger
        Bridge --> Harnesses
        Ledger --> Hook
        Hook --> Harnesses
        Harnesses --> MCP
    end

    UI <-->|"HTTPS + SSE"| TS
    Bridge <-->|"WSS /api/v1/bridge/ws"| TS
    MCP -->|"HTTPS + Bearer token"| TS
```

## Security Model & Sandbox Trust Boundary

- **Opaque `null`-origin iframe:** Every artifact renders inside `<iframe sandbox="allow-scripts allow-forms" referrerpolicy="no-referrer">` (never `allow-same-origin`). Author JavaScript cannot read host cookies, CSRF tokens, `localStorage`, or reach the server API directly.
- **Strict CSP & parent inheritance:** Artifacts receive a strict `<meta http-equiv="Content-Security-Policy">` (`default-src 'none'`, `connect-src 'none'`, `frame-src 'none'`, `object-src 'none'`, `base-uri 'none'`, `form-action 'none'`, vendored assets only from `<public_origin>/vendor/`). Because `srcdoc` frames inherit parent CSP, the host shell allows `'unsafe-inline'` for child scripts/styles while locking down `connect-src 'self'`, `frame-ancestors 'none'`, `base-uri 'self'`, and `form-action 'self'`.
- **Host submit confirmation:** Untrusted iframe JS can call `ArtifactBridge.submit(...)`. In `explicit_submit` mode, the host chrome renders a trusted submit confirmation bar (with an optional per-session auto-confirm toggle). `debounced_live` mode displays a visible live-sync indicator.
- **Scoped credentials:** Separate CSPRNG secrets isolate `agent` (global `LOCAL_ARTIFACTS_AGENT_TOKEN` or per-client scoped `LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS`), `admin`, `browser` (generated and used only in `bearer_only` mode; disabled in `tailscale_header` mode), and per-client `bridge` tokens (stored SHA-256 hashed in `bridge_clients`, never shared with browsers). Using `LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS` (`client_id:token,...`) limits each workstation's agent token to its own `client_id` sessions.
- **CSRF & origin enforcement:** Browser mutations require `Origin == public_origin`, `Sec-Fetch-Site: same-origin` (when sent), and HMAC-verified `X-Artifact-CSRF`.
- **Tailscale Serve only (zero Funnel, fail-closed allowlist):** `tailscale_header` mode trusts `Tailscale-User-Login` strictly behind loopback-bound `tailscale serve`. `LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS` **fails closed at startup when empty** (set comma-separated logins such as `alice@example.com`, or explicit `*` to allow everyone on the tailnet). Because loopback header trust accepts `Tailscale-User-Login` from any local process that can reach `127.0.0.1:<port>`, run `tailscale_header` mode only on a **single-tenant host** where untrusted local users cannot connect to loopback. Public Tailscale Funnel is never enabled.
- **At-least-once delivery & local ledger:** The bridge records each `delivery_id` in its local SQLite ledger (`invoking` is persisted **before** spawning any harness subprocess) and reconciles uncertain deliveries via the bridge-scoped `GET /api/v1/bridge/events/{event_id}` endpoint instead of blindly double-waking agents. Artifacts sharing `(client_id, harness, profile, session_id)` share one `session_bindings` row for per-session FIFO ordering and lineage rotation.
- **Subprocess wake policy & argv visibility:** Unattended fallbacks (`allow_new_session_fallback`, `allow_unattended_exec`) default to `false` and validate `allowed_cwds`, `allowed_profiles`, and `allowed_projects` locally before running. Note that when waking Codex or Antigravity via CLI subprocesses, prompt payloads and flags passed on the command line may be transiently visible to same-host process inspection (`/proc` / `ps`).

## Quickstart: Server

### Option A — Linux systemd + Tailscale Serve (Recommended)

Run from a checkout on your always-on Linux host:

```bash
sudo ./scripts/install-server.sh \
  --configure-tailscale \
  --client-id workstation-1
```

Preview changes first without touching the system:

```bash
./scripts/install-server.sh --configure-tailscale --dry-run
```

What `install-server.sh` does:
1. Creates a dedicated system user (`local-artifacts`) and Python 3.11+ virtualenv under `/opt/local-artifacts/.venv`.
2. Installs `.[server]` and runs `scripts/bundle_vendor.py --verify` (strictly offline).
3. Generates `/etc/local-artifacts/server.env` (`root:<service-group>`, mode `0640`) with separate CSPRNG secrets if absent — never printed to logs or world-readable files, and auto-populates `LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS` from `tailscale status --json` (or `--allowed-tailscale-users <csv>`).
4. Installs and restarts `local-artifacts-server.service` hardened with `StateDirectory=local-artifacts`, `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=strict`, and `ProtectHome=true` (switching to `ProtectHome=tmpfs` + `BindReadOnlyPaths=<venv>` only when installed under `/home/`).
5. Inspects `tailscale serve status --json` (failing closed on errors or raw `TCP`/occupied ports) before configuring `tailscale serve --bg --https=443 http://127.0.0.1:8195`. If port `443` is already occupied, it **refuses to overwrite** and suggests `--tailscale-https-port 8443`. It never runs `tailscale funnel`.

### Option B — Docker Compose

```bash
cp .env.example .env
# Fill in LOCAL_ARTIFACTS_PUBLIC_BASE_URL and generated tokens in .env
docker compose up -d --build
```

Inside the container's isolated network namespace, `docker-compose.yml` sets `LOCAL_ARTIFACTS_BIND_HOST=0.0.0.0` and `LOCAL_ARTIFACTS_ALLOW_PROXY_BIND=true`, while publishing strictly to host loopback (`127.0.0.1:8195:8195`). Persistent SQLite WAL data is stored in the `artifacts_data` named volume mounted at `/data`.

Put Tailscale Serve on the host in front of `127.0.0.1:8195`:

```bash
tailscale serve --bg --https=443 http://127.0.0.1:8195
```

> **Optional Tailscale sidecar:** `docker-compose.yml` includes a commented `tailscale` service block. If you prefer keeping Tailscale inside Compose, uncomment `tailscale` and `tailscale_state`, mount a Tailscale serve config pointing to `http://local-artifacts:8195`, attach both containers to the same Compose network (or use `network_mode: service:tailscale`), and remove the host `ports:` binding.

## Quickstart: Client Workstation

Install with bridge and MCP extras:

```bash
pip install ".[bridge,mcp]"
```

Configure the client securely (tokens are read via hidden prompt or `chmod 600` files — never pass secrets in command history):

```bash
# Interactive hidden prompt (recommended)
local-artifacts setup \
  --url https://your-server.your-tailnet.ts.net \
  --client-id workstation-1

# Or non-interactive with token files
local-artifacts setup \
  --url https://your-server.your-tailnet.ts.net \
  --client-id workstation-1 \
  --token-file ~/.config/local-artifacts/agent.token \
  --bridge-token-file ~/.config/local-artifacts/bridge.token
```

*(You can also pipe a single token at a time with `--token-stdin` or `--bridge-token-stdin`, but do not pass both stdin flags in the same invocation.)*

Install MCP server configs, skills, and auto-pickup hooks for your harnesses (Antigravity, Hermes, Codex — including the Antigravity CLI `mcp(local-artifacts/*)` allow rule):

```bash
local-artifacts install-harness
```

Register and start the OS-native push bridge background service (Windows Scheduled Task via `pythonw.exe`, macOS LaunchAgent, or Linux `systemd --user`):

```bash
local-artifacts install-bridge --start
```

Verify connectivity, bridge health, and harness discovery:

```bash
local-artifacts doctor
```

Convert large PNG/JPEG images or galleries to lightweight WebP before uploading (optional `[media]` extra: `pip install 'local-artifacts[media]'`):

```bash
local-artifacts optimize-media ./images --out ./images_webp --quality 82 --max-side 1600 --json
```

Supports single files or directories (`-r`/`--recursive`), `--fit WxH` center-crop resize, `--max-side N` downscale without upscaling, parallel `--workers`, incremental `.meta.json` caching, and `--force`.

## Artifact Authoring Guide

Artifacts are standalone HTML documents or fragments communicating with the host shell via `window.ArtifactBridge`:

```html
<!doctype html>
<html lang="en">
<body>
  <main class="la-card">
    <h2>Deploy Approval</h2>
    <textarea id="notes" placeholder="Optional notes..."></textarea>
    <button id="approve">Approve</button>
  </main>
  <script src="/vendor/chart.umd.min.js"></script>
  <script>
    let editSeq = 0;
    const bridge = window.ArtifactBridge;
    const initial = bridge.getState();
    const notes = document.getElementById("notes");
    notes.value = initial.notes || "";

    notes.addEventListener("input", () => {
      const seq = ++editSeq;
      bridge.setDirty(true);
      bridge.saveState({ notes: notes.value }) // merge PATCH by default
        .then(() => { if (seq === editSeq) bridge.setDirty(false); })
        .catch(() => {});
    });

    document.getElementById("approve").addEventListener("click", () => {
      bridge.submit("approve", { notes: notes.value });
    });

    bridge.onHostMessage((msg) => {
      if (msg.type === "agent_reply") {
        bridge.notify("Agent replied: " + msg.message, "success");
      }
    });

    bridge.ready();
  </script>
</body>
</html>
```

### Key SDK Methods

- `getState()` — Synchronous deep clone of the current persisted state.
- `saveState(patchOrState, { merge: true })` — Saves draft state (`PATCH` RFC 7396 when `merge: true`, full `PUT` replace when `merge: false`).
- `submit(action, payload?, { state?, allowConcurrent? })` — Sends an interactive event back to the bound agent session.
- `notify(message, level?)` — Displays a toast inside the host chrome.
- `setDirty(bool)` — Tracks unsaved edits so incoming HTML updates prompt instead of clobbering input. Partial `merge: true` saves do not clear an explicit `setDirty(true)` marker — call `setDirty(false)` after a merge save succeeds (or use a full `merge: false` save / `submit()`).
- `onHostMessage(fn)` / `onStateChanged(fn)` / `onMediaChanged(fn)` / `onBeforeReload(fn)` — Lifecycle subscriptions returning an unsubscribe function.
- `getMedia()` / `openLightbox({ items, index })` / `mediaUrl(...)` — Returns the current media list (canonical tokenless `src` + ephemeral capability `url`), opens the built-in host fullscreen lightbox, and resolves artifact media capability URLs.
- `openArtifact(idOrUrl, { newTab? })` — Requests host-mediated navigation to another artifact (`art_<hex>`, `/a/art_<hex>`, or `http(s)://<parentOrigin>/a/art_<hex>`) with gesture activation checks and queued-write flushing.
- `ready()` / `getMeta()` — Signals readiness and exposes metadata (`artifactId`, `version`, `pushMode`, `debounceMs`, `stateSchemaVersion`, `sdkVersion`, `theme`, `title`).

### Media Attachments & Host Lightbox (Zero-Base64)

Local-artifacts stores images, video, and audio on disk under `<data_dir>/media/` and streams them via O(1) RAM HTTP `Range` responses protected by scoped capability URLs (`<public_origin>/media/<artifact_id>/...`). Do not inline media as base64 data URIs in artifact HTML.

- **Clean v1 publish via reservation:** attach local files with `publish_artifact(..., media_paths=[...])` (MCP) or `local-artifacts publish ... --media <[alias=]path>` (CLI), and reference them in HTML as `media:<alias_or_basename>`. The server reserves a draft slot, uploads attachments, substitutes signed URLs, and commits v1 cleanly.
- **Manage attachments:** MCP `upload_media`, `list_media`, `delete_media`; CLI `local-artifacts upload`, `local-artifacts media-list`, `local-artifacts media-delete`.
- **Supported formats:** PNG, JPG, WebP, GIF, MP4, WebM, MOV, MP3, WAV, OGG. **SVG, HTML, and JS attachments are rejected.** Note that server-side header validation does not guarantee browser codec support across all devices.
- **Mobile video & fullscreen lightbox:** use `<video controls playsinline>` for iOS Safari inline playback. `<img>` elements get automatic click-to-open host fullscreen lightbox (`<img>` auto-lightbox); opt out with `data-no-lightbox`, group galleries with `data-lightbox-group`, or open programmatically with `ArtifactBridge.openLightbox({ items, index })`.
- **Live-streaming galleries & smart auto-reload:** Uploading or deleting media pushes `artifact.media_changed` over SSE so open galleries receive live updates via `ArtifactBridge.getMedia()` and `ArtifactBridge.onMediaChanged(fn)` without reloading the iframe. Keep `src` as the canonical tokenless path and treat `url` as an ephemeral capability URL — persist `media_id` or `src` in state, never full resolved objects containing `?mt=`. When new HTML versions arrive while the frame is idle, the host auto-reloads safely; if the user has unsaved edits, an open lightbox, active input focus, or playing `<video>`/`<audio>`, it defers to a non-destructive reload banner.
- **Historical version caveat:** deleting an attachment removes its file from disk, so older artifact versions that still reference that `media_id` will return `404` for that asset.

### Artifact-to-Artifact Navigation (`openArtifact` & 1-Tap Links)

Artifacts can link directly to other artifacts on the same server without leaving the sandbox trust boundary, using either `window.ArtifactBridge.openArtifact(idOrUrl, { newTab? })` or automatic 1-tap click interception:

- **Accepted inputs:** bare canonical `art_<hex>` (`16..64` lowercase hex chars), same-origin `/a/art_<hex>`, or full `http(s)://<parentOrigin>/a/art_<hex>` (for example `https://artifacts.example.ts.net/a/art_0123456789abcdef`). Query strings, fragments, `..`, `%`, `\`, control chars, and cross-origin URLs are rejected.
- **Return value:** returns a Promise resolving to `{ artifactId, requested, navigated, newTab, sameArtifact }`. Same-tab settlement is best-effort as the page unloads; for new-tab requests, `window.open(..., "noopener,noreferrer")` returns `null` per WHATWG, so `requested: true` indicates the open request was issued.
- **Error codes:**
  - *SDK pre-flight:* `BRIDGE_DISPOSED`, `INVALID_ARTIFACT_ID`, `USER_ACTIVATION_REQUIRED`, `WRITE_FAILED`, `WRITE_DRAIN_LIMIT`
  - *Host:* `INVALID_REQUEST`, `FRAME_NOT_READY`, `NAVIGATION_IN_PROGRESS`, `USER_CANCELLED`, `NAVIGATION_UNAVAILABLE`, `NAVIGATION_FAILED`
- **Queued-write barrier:** same-tab navigation to a different artifact waits for pending SDK `saveState` calls (including saves queued behind a submit once that submit settles) to succeed before navigating, aborting with `WRITE_FAILED` if any fails or `WRITE_DRAIN_LIMIT` if writes keep arriving past the 32-wave drain cap. Explicit `setDirty(true)` persists across partial `merge: true` saves until cleared by a full `merge: false` save, `submit()`, or `setDirty(false)`.
- **Security & activation:** guarded by a single-use 5s SDK gesture grant (`activationConsumed` latched per trusted gesture, even where `navigator.userActivation` exists; requires `isTrusted === true`, and `touchstart`, `wheel`, and `input` do not grant activation) plus a host-side `navigator.userActivation.isActive` check when available. The host prompts with a trusted `window.confirm` whenever unsaved work exists or when `navigator.userActivation` is present and `isActive` is `false` — untrusted iframe code cannot bypass it (`force` is ignored).
- **Automatic 1-tap click interception:** primary unmodified clicks on `<a href="/a/art_<hex>">`, `<a href="<parentOrigin>/a/art_<hex>">`, and `[data-artifact-id="art_<hex>"]` delegate to `openArtifact` automatically.
  - *Opt-out & modifiers:* `data-no-open-artifact`, `download`, non-standard `target`, modifier clicks, and right/middle-click bypass interception. Use `data-artifact-new-tab` or `target="_blank"` to open in a new tab.
  - *Lightbox precedence:* an explicit `img[data-lightbox]` inside a link opens the lightbox and prevents navigation; an ordinary `<img>` inside `[data-artifact-id]` navigates only.
- **Browser caveats:** real iOS Safari and desktop browser checks remain recommended for popup blocking, transient activation behavior, and bfcache Back restoration.

### Push Modes

- **`explicit_submit` (default):** State saves silently; the agent wakes only when the user submits (and confirms in host chrome).
- **`debounced_live`:** Draft saves schedule a trailing-edge server-side debounce timer (`500`–`30000` ms) that coalesces rapid edits before waking the agent.

### Session Inbox, Auto-Pickup Hooks & Zero-Token Wait

- **Local `session_inbox` (`bridge_state.db`):** Every pushed event is stored locally keyed to `(harness, session_id)` with an `inject_source` provenance column (`direct` vs `hook`) so direct CLI wakes and deferred hook injections never double-deliver the same event.
- **Auto-pickup hooks (`local-artifacts-hook`):** Installed by `local-artifacts install-harness` for Antigravity (`PreInvocation`), Codex (`UserPromptSubmit`), and Hermes (`pre_llm_call`). When a session was closed or unreachable during push delivery, the hook checks `session_inbox` with zero network/token overhead and injects pending `<artifact_event>` payloads on the next turn.
- **Optional zero-token waiter:** Run `local-artifacts wait --artifact <artifact_id>` to block locally on `bridge_state.db` without burning tokens until a submission arrives.
- **Local ACK sync:** Replying, updating, or acknowledging an event with `ack_event_id` (via MCP or CLI) also marks the corresponding row acknowledged in the local `session_inbox`.

### Built-in Artifact Templates

`local-artifacts` ships reusable, CSP-compliant HTML templates that agents and scripts can render from validated JSON specs via Python or the CLI:

- **`review-gallery`** — Mobile-first multi-view image review gallery featuring a dense thumbnail grid (3 columns on phones), instant search (`-exclude` supported) and customizable filter rows, detail inspector modal with per-item multi-view tiles, notes textarea (`16px` iOS-safe font floor) and configurable 1-tap review actions, slim sticky Submit bar that preserves sibling artifact state and clears queued picks on confirm, sprite-sheet (`crop`) or direct (`media:<alias>` / `/media/...`) attachment support, and a custom lightbox with tap/pinch zoom, smooth 1-finger pan, and an edge-to-edge `100vw × 100dvh` 4-corner expand toggle (filling the full iframe viewport beneath the host chrome).

```bash
# List templates, inspect JSON Schema, or emit a sample spec
local-artifacts template list
local-artifacts template schema review-gallery
local-artifacts template sample review-gallery > spec.json

# Render a sample or custom JSON spec to standalone preview HTML
local-artifacts template render review-gallery --sample -o ./gallery.html
local-artifacts template render review-gallery --data-file ./spec.json -o ./gallery.html

# Publish directly from a template + media attachments (pass --harness/--session-id or --no-await-input)
local-artifacts publish --title "Asset Review" \
  --template review-gallery --template-data ./spec.json \
  --media sheet_01=./sheet_01.webp

# Quick interactive demo publish using the built-in sample
local-artifacts publish --title "Gallery Demo" --template review-gallery --template-sample --no-await-input

# Update an existing artifact with fresh attachments (media:<alias> only resolves --media flags passed in the same command;
# to reuse already-uploaded media on update without re-uploading, reference canonical /media/<artifact_id>/<media_id> paths in spec.json)
local-artifacts update <artifact_id> \
  --template review-gallery --template-data ./spec.json \
  --media sheet_01=./sheet_01.webp
```

**Data & submission contract:**
- Images must use either `src` (`media:<alias>`, tokenless `/media/<artifact_id>/<media_id>`, `med_<id>`, or raster `data:image/(png|jpeg|webp|gif);base64,...`) OR `crop` (`{ alias | src, col, row, cols, rows }`), never both and never external `http(s)` URLs (blocked by sandbox CSP).
- Per-item `actions` defaults to `spec.actions` when omitted (`null`), or disables actions for that item when set to `[]`.
- Set `review_revision` on an item when replacing its reviewable images under the same `id` so stale approvals from an earlier revision are invalidated reliably (comparing `review_revision` symmetrically, plus existing `submit_meta` keys).
- Decisions are persisted under `state_key` (default `"decisions"`) without disturbing sibling state keys and submitted under `submit_action` (default `"gallery_review_submit"`) as `{ "decisions": [{ "item_id", "decision", "views", "note", "review_revision"?, ...submit_meta }] }`.
- Standalone HTML opened directly from disk runs in read-only preview mode until published through `local-artifacts`.

### Vendored Libraries & CSP

External CDNs and `fetch()` are blocked inside artifacts. Declare built-in libraries by alias using `libraries: [...]` (API/MCP) or `--library <alias>` (CLI), or reference vendored scripts using legacy `/vendor/...` paths — the server automatically injects or rewrites them to content-addressed `/vendor/<name>.<hash8>.min.js` URLs:

- `chartjs` — Charts (`Chart`)
- `marked` — Markdown rendering (`marked`)
- `mermaid` — Diagrams (`mermaid`)
- `lucide` — Icons (`lucide`)

## Operations

### Single-Process Coordinator

Run **one server process per SQLite DB + media directory** (`artifacts.db` + `<data_dir>/media/`). Multi-worker uvicorn/gunicorn deployments sharing the same DB/media directory are unsupported because live SSE fanout, WebSocket bridge routing, quota reservation coordination, and retention pruning run in-process.

### Online Backup & Restore

Create a consistent SQLite backup while the server is running:

```bash
sudo -u local-artifacts /opt/local-artifacts/.venv/bin/local-artifacts-server \
  --env-file /etc/local-artifacts/server.env \
  --backup /var/lib/local-artifacts/backups/artifacts-$(date +%Y%m%d).db
```

Always **back up and restore `<data_dir>/media/` alongside `artifacts.db`** (e.g., `/var/lib/local-artifacts/media/` together with `artifacts.db`, or `/data/media/` inside the Docker `artifacts_data` volume) so attachment bytes stay consistent with database rows. Deleting an attachment via `delete_media` / `media-delete` removes its file on disk, so historical artifact versions referencing that asset will return `404`.

### Retention, Media Quotas & Maintenance

The server runs hourly retention pruning and orphan media cleanup controlled by environment variables (see [`.env.example`](.env.example)):

- `LOCAL_ARTIFACTS_RETENTION_DELIVERIES_DAYS` (default: `14`)
- `LOCAL_ARTIFACTS_RETENTION_CHANGELOG_DAYS` (default: `7`)
- `LOCAL_ARTIFACTS_RETENTION_LIVE_EVENTS_DAYS` (default: `3`)
- `LOCAL_ARTIFACTS_MAX_MEDIA_BYTES` (default: `104857600`, 100 MiB per file)
- `LOCAL_ARTIFACTS_MAX_ARTIFACT_MEDIA_BYTES` (default: `262144000`, 250 MiB per artifact)
- `LOCAL_ARTIFACTS_MAX_TOTAL_MEDIA_BYTES` (default: `10737418240`, 10 GiB global)
- `LOCAL_ARTIFACTS_MAX_ARTIFACT_MEDIA_COUNT` (default: `50`)
- `LOCAL_ARTIFACTS_MEDIA_TOKEN_TTL_SEC` (default: `3600`, 1 hour)

### Troubleshooting

- Run `local-artifacts doctor` on the workstation to verify `/api/v1/health`, local bridge health (`127.0.0.1:8196/health`), and harness binary discovery.
- On Linux server: `journalctl -u local-artifacts-server -f`
- On Linux bridge: `journalctl --user -u local-artifacts-bridge -f`
- On macOS/Windows bridge: inspect logs under your OS state directory (`logs/bridge.log`).

### Uninstall

**Server (preserves data):**

```bash
sudo ./scripts/install-server.sh --uninstall
```

This disables and removes `local-artifacts-server.service` while **preserving** `/var/lib/local-artifacts` and `/etc/local-artifacts/server.env`.

**Bridge service:**

```bash
local-artifacts install-bridge --uninstall
```

## Privacy & License

Hosted storage stays on your own host and tailnet; interactive submissions forwarded to a connected agent harness are subject to that harness/model provider's policy — see [PRIVACY.md](PRIVACY.md).

Released under the [MIT License](LICENSE).

[![M8ven Score](https://m8ven.ai/badge/mcp/hoyin1600p-local-artifacts-gmp7k4?v=65f965e4e1b8981261071f5da97fcdfa)](https://m8ven.ai/mcp/hoyin1600p-local-artifacts-gmp7k4?s=readme)

<!-- m8ven-verify: 6b3659adcc7aa10892d890de199d19dd731e4671acd39ffacf04faa6 -->
