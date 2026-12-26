# Local Artifacts Authoring Reference

This reference describes how to build sandboxed, interactive HTML artifacts hosted by `local-artifacts`.

## Runtime Environment & Sandbox Constraints

Each artifact renders inside an isolated `<iframe sandbox="allow-scripts allow-forms" referrerpolicy="no-referrer">` with an opaque `null` origin.

The host automatically injects the following before author scripts execute:
- A strict `<meta http-equiv="Content-Security-Policy">` tag as the first child of `<head>`:
  - `default-src 'none'`
  - `script-src 'unsafe-inline' <public_origin>/vendor/`
  - `style-src 'unsafe-inline' <public_origin>/vendor/`
  - `img-src data: blob: <public_origin>/vendor/ <public_origin>/media/<artifact_id>/`
  - `font-src data: <public_origin>/vendor/`
  - `media-src data: blob: <public_origin>/media/<artifact_id>/`
  - `connect-src 'none'` (no `fetch`, `XMLHttpRequest`, `WebSocket`, or `EventSource`)
  - `frame-src 'none'`, `object-src 'none'`, `base-uri 'none'`, `form-action 'none'`
- `artifact-theme.css` (dark/light CSS variables and mobile-first utilities)
- `artifact-bridge.js` (exposing frozen `window.ArtifactBridge`)
- An in-memory `localStorage` / `sessionStorage` polyfill if opaque-origin storage access throws `SecurityError`.

### Important Rules
- **Do NOT use external CDNs** (no Google Fonts, jsDelivr, unpkg, or cdnjs URLs).
- **Do NOT call `fetch()`, `XMLHttpRequest`, or `WebSocket`** from artifact HTML — `connect-src 'none'` blocks them. Use `window.ArtifactBridge` instead.
- **Do NOT add your own `<meta http-equiv="Content-Security-Policy">` or `<base>` tags** — the server strips them.
- **Do NOT rely on `window.parent` directly** — only communicate through `window.ArtifactBridge`.

## Vendored Libraries

Request optional libraries via the `libraries` parameter on `publish_artifact` / `update_artifact` (or repeated `--library` flags in the CLI).

Supported aliases:
- `chartjs` — Chart.js 4.x (`window.Chart`)
- `marked` — Marked 15.x (`window.marked`)
- `mermaid` — Mermaid 11.x (`window.mermaid`)
- `lucide` — Lucide icons UMD (`window.lucide`)

Pass the library aliases in `libraries: ["chartjs", "marked"]`; the host injects their content-addressed `<public_origin>/vendor/...` scripts automatically.

## `window.ArtifactBridge` SDK API

`window.ArtifactBridge` is frozen (`Object.freeze`) and available immediately when author scripts execute.

### `getState() -> object`
Synchronous deep clone of the current persisted artifact state (seeded from `initial_state` and updated with saved drafts).

### `saveState(patchOrState, opts?) -> Promise<{ stateRevision: number }>`
Persists draft state to the server with optimistic concurrency control.
- `opts.merge` (boolean, default `true`):
  - `true`: sends an RFC 7396 JSON Merge Patch (`PATCH`). Set a key to `null` to delete it.
  - `false`: replaces the entire state object (`PUT`).
- Returns a Promise resolving with `{ stateRevision }`.

### `submit(action, payload?, opts?) -> Promise<object>`
Sends a user action to the server and (for interactive artifacts) wakes the bound agent session.
- `action` (string): concise event name such as `"approve"`, `"submit_form"`, or `"request_revision"`.
- `payload` (object, optional): structured JSON payload delivered to the agent.
- `opts.state` (object, optional): state snapshot to persist atomically with the submission (defaults to current state).
- `opts.allowConcurrent` (boolean, optional): set `true` only if intentional rapid repeated submits are expected; by default accidental double-clicks are suppressed.
- In `explicit_submit` mode, the host shows a trusted host-owned confirmation bar before sending to the agent (unless the user enabled auto-confirm for the session).

### `notify(message, level?) -> void`
Displays a non-blocking host toast message.
- `level`: `"info"` (default), `"success"`, `"warning"`, or `"error"`.

### `setDirty(isDirty) -> void`
Updates the host chrome unsaved-changes indicator (`CLEAN` vs `DIRTY`). When dirty, incoming HTML version updates show a non-destructive **"Update available — Reload"** banner instead of auto-reloading over the user's input.
- **Compatibility note:** explicit `setDirty(true)` persists across partial `merge: true` (`PATCH`) saves and failed-save recovery so an unrelated partial save cannot hide unsaved edits. Call `setDirty(false)` once a `merge: true` save succeeds (or persist via a full `merge: false` `PUT` save covering the same dirty sequence or a successful `submit()`). After any failed save, call `setDirty(false)` once a merge retry succeeds, even if you never called `setDirty(true)`.

### `onHostMessage(handler) -> unsubscribeFn`
Subscribes to live replies sent by the agent via `reply_to_artifact` (or `update_artifact` with `reply_message`) without reloading the iframe HTML.
- Handler receives `{ type: "agent_reply", message, status, hostData, artifactVersion, timestamp }`.
- Returns an unsubscribe function.

### `onStateChanged(handler) -> unsubscribeFn`
Subscribes to authoritative state updates (for example after an agent `state_patch` or another browser tab saving state).
- Handler receives `{ state, stateRevision, source }`.
- Returns an unsubscribe function.

### `getMedia() -> MediaItem[]`
Returns a synchronous deep clone of the artifact's current media attachments (seeded from bootstrap and updated live on `artifact.media_changed` events).
- Each item exposes `{ media_id, artifact_id, filename, mime_type, size_bytes, sha256, src, url, width, height, duration_ms, created_at_ms }`.
- **`src` vs `url` semantics:** `src` is the canonical tokenless path (`/media/<artifact_id>/<media_id>`) and is safe to persist in artifact state. `url` is an ephemeral resolved capability URL (with `?mt=` in `bearer_only` mode) for immediate rendering only. **Always persist `media_id` or `src` — never persist full resolved objects or URLs containing `?mt=`.**

### `onMediaChanged(handler) -> unsubscribeFn`
Subscribes to live media uploads, deletions, and sync snapshots without reloading the iframe HTML.
- Handler receives a deep-cloned `{ media, action, mediaId, timestamp }` payload (`action` is `"uploaded"`, `"deleted"`, or `"sync"`).
- When the host rotates the capability token alongside a media update, the SDK updates its private `mediaToken` and re-normalizes `currentMedia` **before** invoking subscribers (without mutating existing playing `<video>` DOM URLs).
- Returns an unsubscribe function.

### `onBeforeReload(handler) -> unsubscribeFn`
Called before the host reloads the iframe for a new HTML version, giving you a chance to flush pending UI state or clean up timers.
- Returns an unsubscribe function.

### `ready() -> void`
Signals to the host chrome that initial rendering is complete (`BOOTING -> READY`). Call once after binding DOM handlers and rendering initial state.

### `getMeta() -> object`
Returns read-only metadata:
`{ artifactId, version, pushMode, debounceMs, stateSchemaVersion, sdkVersion, theme }`.

### `openLightbox({ items, index }) -> void`
Opens the trusted host-owned fullscreen lightbox viewer (zoom/pan, keyboard/swipe navigation, safe-area close control).
- `items`: array of `{ type, src, alt?, caption?, poster? }` objects (bare URL strings are ignored).
  - `type`: `"image"` (default) or `"video"`.
  - `src`: required URL string (signed media URL from `media:<alias_or_basename>` substitution or `ArtifactBridge.mediaUrl(...)`).
  - `alt` (optional string, up to 512 chars), `caption` (optional string, up to 1024 chars), `poster` (optional string, used only when `type === "video"`).
- `index` (integer, default `0`): zero-based starting item index.

### `mediaUrl(idOrPath) -> string`
Resolves a same-artifact media target (`<media_id>`, `<media_id>.<ext>`, `/media/<artifact_id>/...`, or `<public_origin>/media/<artifact_id>/...`) to a capability URL carrying the current `?mt=` token when applicable. Does **not** resolve `media:<alias>` placeholders — those are substituted server-side during publish/update.

### `refreshMediaToken() -> Promise<string>`
Requests a fresh `?mt=` capability token from the host (`POST /api/v1/browser/artifacts/{artifact_id}/media-token`) for long-lived `bearer_only` tabs, updates the private token used by `mediaUrl(...)`, `getMedia()`, and `openLightbox(...)`, and resolves with the refreshed token string. Token rotation is monotonic — older expiring tokens never overwrite a newer active token, and `mediaToken` is never exposed on `getMeta()`. On token-only rotation (no media list change), the SDK updates its private token cache silently without firing a redundant `onMediaChanged` event or disrupting playing `<video>` elements; read fresh URLs via `getMedia()` or `mediaUrl()` when mounting new elements.

### `openArtifact(idOrUrl, opts?) -> Promise<{ artifactId, requested, navigated, newTab, sameArtifact }>`
Requests host-mediated navigation to another artifact on the same `local-artifacts` origin.
- **Accepted `idOrUrl` formats:**
  - Bare canonical `art_<hex>` (`16..64` lowercase hex characters)
  - Same-origin path `/a/art_<hex>`
  - Full URL `http(s)://<parentOrigin>/a/art_<hex>` (e.g. `https://artifacts.example.ts.net/a/art_0123456789abcdef`)
  - Rejects query strings, fragments, `..`, `%`, `\`, control characters, and cross-origin URLs.
- **Options:** `opts.newTab` (boolean, optional) requests opening the target in a new browser tab.
- **Return value:** Promise resolving to `{ artifactId, requested, navigated, newTab, sameArtifact }`.
  - Same-tab settlement is best-effort as the page unloads.
  - Because `window.open(..., "noopener,noreferrer")` returns `null` per WHATWG, `requested: true` indicates the open request was issued (not a guarantee against popup blocking).
- **Error codes:**
  - *SDK pre-flight:* `BRIDGE_DISPOSED`, `INVALID_ARTIFACT_ID`, `USER_ACTIVATION_REQUIRED`, `WRITE_FAILED`, `WRITE_DRAIN_LIMIT`
  - *Host:* `INVALID_REQUEST`, `FRAME_NOT_READY`, `NAVIGATION_IN_PROGRESS`, `USER_CANCELLED`, `NAVIGATION_UNAVAILABLE`, `NAVIGATION_FAILED`
- **Queued-write barrier:** same-tab navigation to a different artifact waits for pending SDK `saveState` calls (including saves queued behind a submit once that submit settles) to succeed before proceeding, aborting with `WRITE_FAILED` if any fails or `WRITE_DRAIN_LIMIT` if writes keep arriving past the 32-wave drain cap. Unconfirmed `submit` confirmations do not stall navigation and instead trigger the host unsaved-work prompt.
- **Explicit dirty state:** calling `setDirty(true)` persists across partial `merge: true` (`PATCH`) saves until cleared by a full `merge: false` (`PUT`) save covering the same dirty sequence, a successful `submit()`, or `setDirty(false)`.
- **Security & user activation:**
  - Requires a single-use 5s SDK gesture grant (`activationConsumed` latched per trusted gesture, even where `navigator.userActivation` exists; `isTrusted === true`, and `touchstart`, `wheel`, and `input` do not grant activation) plus a host-side `navigator.userActivation.isActive` check when available.
  - The host prompts with a trusted `window.confirm` whenever unsaved work exists or when `navigator.userActivation` is present and `isActive` is `false` — untrusted iframe code cannot bypass this check (`force` is ignored).

### Automatic 1-Tap Artifact Navigation
The SDK automatically intercepts primary unmodified clicks and delegates them to `openArtifact(...)`:
- **Matched elements:** `<a href="/a/art_<hex>">`, `<a href="<parentOrigin>/a/art_<hex>">`, and `[data-artifact-id="art_<hex>"]`.
- **New tab:** add `data-artifact-new-tab` or `target="_blank"`.
- **Opt-out & modifiers:** `data-no-open-artifact`, `download`, non-standard `target`, modifier clicks, and right/middle-clicks skip interception.
- **Lightbox precedence:** an explicit `img[data-lightbox]` inside a link opens the fullscreen lightbox and prevents navigation; an ordinary `<img>` inside `[data-artifact-id]` navigates only.
- **Browser caveats:** real iOS Safari and desktop browser checks remain recommended for popup blocking, transient activation timing, and bfcache Back restoration.

```html
<!-- Same-tab link -->
<a href="/a/art_0123456789abcdef">Open Summary</a>
<!-- New-tab card -->
<button type="button" data-artifact-id="art_0123456789abcdef" data-artifact-new-tab>Open in New Tab</button>
<!-- Opt out of interception -->
<a href="https://artifacts.example.test/a/art_0123456789abcdef" data-no-open-artifact>Raw Link</a>
```

### Smart HTML Auto-Reload Guard
When a newer HTML version is published while an artifact is open, the host automatically checks whether it is safe to reload without disrupting the user:
- Auto-reload proceeds **only** when the artifact is `CLEAN` (no unsaved edits, not saving, not in conflict), viewing `"latest"`, no submit confirmation or submit request is in flight, the lightbox is closed, no editable host or iframe input is focused, no `<video>`/`<audio>` element is actively playing, and both host and iframe have been idle for at least `1500ms`.
- Immediately before auto-reloading, the host sends an on-demand activity check (`host.query_activity` -> `bridge.activity_reply`) to confirm live focus, media playback, and recent interaction age inside the iframe.
- If any guard condition blocks auto-reload, the host leaves the current frame untouched and displays a non-destructive **"Update available — Reload"** banner.

## Disk-Backed Media Workflow (Zero-Base64)

Avoid embedding images, video, or audio as `data:...;base64,...` inside artifact HTML. Base64 inflates the 2 MiB HTML limit, defeats HTTP `Range` streaming, and increases memory pressure on mobile devices.

### Publishing & Managing Media
- **Clean v1 publish via reservation:** pass `media_paths=[...]` to `publish_artifact(...)` (MCP) or repeated `--media <[alias=]path>` flags to `local-artifacts publish` (CLI). The server reserves an unpublished draft slot, streams the files to disk under `<data_dir>/media/`, replaces `media:<alias_or_basename>` placeholders in your HTML with signed capability URLs, and commits a clean **v1** publish with no broken image flash.
- **Standalone upload / list / delete:**
  - MCP: `upload_media`, `list_media`, `delete_media`
  - CLI: `local-artifacts upload`, `local-artifacts media-list`, `local-artifacts media-delete`, or `local-artifacts update <artifact_id> --media <[alias=]path>` (uploads attachments before updating HTML)
- **Historical version caveat:** deleting an attachment removes its backing file from `<data_dir>/media/`; any historical artifact version that still references that `media_id` will receive `404` for that asset.

### Optimizing Images to WebP (`local-artifacts optimize-media`)
Before uploading large PNG/JPEG images or multi-image review boards, convert them to lightweight WebP using the built-in CLI subcommand (requires the optional `[media]` extra: `pip install 'local-artifacts[media]'`):

```bash
# Convert a folder of images to WebP in parallel (default quality=82, method=4)
local-artifacts optimize-media ./images --out ./images_webp --quality 82 --json

# Convert recursively, preserving subfolder structure
local-artifacts optimize-media ./images --out ./images_webp -r --json

# Shrink longest edge to at most N px (no upscale)
local-artifacts optimize-media ./hero.png --out ./hero.webp --max-side 1600 --json

# Center-crop / cover-resize to exact dimensions (e.g. tile size 900x1583)
local-artifacts optimize-media ./tiles --out ./tiles_webp --fit 900x1583 --quality 82 --json
```

- **Flags:** `--out <file|dir>`, `-r`/`--recursive`, `--quality 1..100` (`82`), `--method 0..6` (`4`), `--fit WxH`, `--max-side N` (mutually exclusive with `--fit`), `--force`, `--workers N`, `--json`.
- **Incremental caching & safety:** skips already-converted files when the output `.webp` exists and its versioned `.meta.json` sidecar matches `(owner, schema_version, pipeline_version, params_key, source_path_sha256, source_size, source_mtime_ns, dest_size, dest_sha256)` (never stores plaintext local paths, and detects externally altered outputs). Refuses overwriting user-owned same-stem `.webp` files in default directory and single-file modes without `--out`/`--force`, refuses single-file in-place `.webp` overwrites unless a different `--out` is supplied (or `allow_in_place=True` in Python), rejects unsafe recursive input/output overlaps before any writes occur, and skips a nested `--out` directory during `-r` scans. Rejects animated/multi-page images (except `MPO` multi-picture phone JPEGs, which encode their primary frame), out-of-range `I` / raw `F` HDR modes, and outputs exceeding `16383` px per side cleanly; scales 16-bit grayscale (`I;16`, `I;16L`, `I;16B`, `I;16N`, and `I` in `0..65535` with `tRNS`), converts embedded ICC profiles (including Display P3, Adobe RGB, grayscale ICC with alpha, and CMYK, with safe fallback on invalid profiles) to sRGB via source-box cover resizing (`ImageOps.fit`), applies EXIF orientation, preserves alpha (`RGBA`, `LA`, `PA`, `RGBa`, RGBA palettes, and `tRNS`), and writes atomically honoring the active process umask (preserving existing destination mode on overwrites).
- **Python import (for custom publisher scripts):**
  ```python
  from local_artifacts.media_optimize import (
      convert_file_to_webp,
      optimize_images_to_webp,
      save_pil_webp,
  )
  ```

### Supported Formats & Codec Caveat
- **Images:** PNG, JPG, WebP, GIF
- **Video:** MP4, WebM, MOV
- **Audio:** MP3, WAV, OGG
- **Disallowed:** SVG, HTML, and JS attachments are strictly rejected for security.
- Server-side header/magic-byte validation **does not guarantee browser codec support** (for example, HEVC or ProRes inside MP4/MOV may not play in every mobile or desktop browser).

### Mobile Playback & Built-In Host Lightbox
- Always include `controls playsinline` on `<video controls playsinline>` so iOS Safari allows inline playback instead of forcing fullscreen takeover.
- Eligible `<img>` elements automatically open the built-in host fullscreen lightbox when clicked or tapped (`<img>` auto-lightbox).
  - Auto-lightbox automatically skips images with `data-no-lightbox`, `onclick`, `role="button"`, or `tabindex` (other than `tabindex="-1"`), as well as images inside `[onclick]`, `[role="button"]`, `[tabindex]:not([tabindex="-1"])`, `[data-artifact-id]`, `a[href]`, `button`, `summary`, `label`, `input`, `select`, or `textarea` — unless `data-lightbox` is explicitly set.
  - Add `data-lightbox-group="<group-name>"` to group related images into a navigable gallery.
  - Call `ArtifactBridge.openLightbox({ items, index })` to launch the lightbox programmatically.

### Live-Appending Media Gallery + Feedback Pattern
For streaming image/video generation or review galleries where new clips arrive while the user is watching or commenting, reconcile DOM nodes by `media_id` instead of re-rendering the entire container or replacing HTML. That keeps existing `<video controls playsinline>` elements playing smoothly and preserves scroll position:

```js
(function () {
  const bridge = window.ArtifactBridge;
  const gallery = document.getElementById("gallery");
  const cardsById = new Map();
  let feedback = (bridge.getState().feedback && typeof bridge.getState().feedback === "object")
    ? bridge.getState().feedback
    : {};

  function applyFeedbackToCard(mediaId, card) {
    const note = card.querySelector("textarea");
    const entry = feedback[mediaId] || {};
    if (note && document.activeElement !== note) {
      note.value = typeof entry.note === "string" ? entry.note : "";
    }
  }

  function reconcileGallery(items) {
    const seen = new Set();
    for (const item of items) {
      const id = item.media_id;
      if (!id) continue;
      seen.add(id);
      let card = cardsById.get(id);
      if (!card) {
        card = document.createElement("article");
        card.dataset.mediaId = id;
        const isVideo = item.mime_type.indexOf("video/") === 0;
        const mediaEl = document.createElement(isVideo ? "video" : "img");
        if (isVideo) {
          mediaEl.controls = true;
          mediaEl.playsInline = true;
        } else {
          mediaEl.setAttribute("data-lightbox-group", "live-gallery");
          mediaEl.alt = item.filename || id;
        }
        // Render from ephemeral item.url; persist only item.media_id / item.src in state.
        mediaEl.src = item.url || bridge.mediaUrl(item.src);

        const note = document.createElement("textarea");
        note.placeholder = "Notes for " + (item.filename || id) + "...";
        note.addEventListener("input", () => {
          const nextEntry = { src: item.src, note: note.value };
          feedback[id] = nextEntry;
          bridge.setDirty(true);
          bridge.saveState({ feedback: { [id]: nextEntry } }, { merge: true }).then(() => {
            bridge.setDirty(false);
          }).catch(() => {});
        });

        card.appendChild(mediaEl);
        card.appendChild(note);
        cardsById.set(id, card);
        gallery.appendChild(card);
      }
      applyFeedbackToCard(id, card);
    }

    for (const [id, card] of cardsById.entries()) {
      if (!seen.has(id)) {
        const video = card.querySelector("video");
        if (video) {
          video.pause();
          video.removeAttribute("src");
          video.load();
        }
        card.remove();
        cardsById.delete(id);
      }
    }
  }

  reconcileGallery(bridge.getMedia());

  bridge.onMediaChanged((evt) => {
    if (evt && Array.isArray(evt.media)) {
      reconcileGallery(evt.media);
    }
  });

  bridge.onStateChanged((evt) => {
    if (evt && evt.state && typeof evt.state.feedback === "object" && evt.state.feedback) {
      feedback = evt.state.feedback;
      for (const [id, card] of cardsById.entries()) {
        applyFeedbackToCard(id, card);
      }
    }
  });

  bridge.ready();
})();
```

Pair live media uploads with `update_artifact(..., state_patch=...)` on the agent side: the gallery appends new clips cleanly through `onMediaChanged`, updates notes/status metadata through `onStateChanged`, and preserves user drafts through `saveState(..., { merge: true })`.

## Built-in Templates (`review-gallery`)

For mobile-first multi-view visual review galleries (supporting both direct `media:<alias>` / tokenless `/media/<artifact_id>/<media_id>` attachments and sprite-sheet cropped contact sheets), use the built-in `review-gallery` template instead of hand-writing gallery CSS/JS from scratch:

- **CLI:**
  - `local-artifacts template list [--json]`
  - `local-artifacts template schema review-gallery`
  - `local-artifacts template sample review-gallery`
  - `local-artifacts template render review-gallery --data-file spec.json -o gallery.html`
  - `local-artifacts publish --title "Review" --template review-gallery --template-data spec.json --media sheet_01=./sheet_01.webp` (supply `--harness`/`--session-id` for interactive wakes, or `--no-await-input` for standalone; pass `--template-sample` for a quick demo)
  - `local-artifacts update <artifact_id> --template review-gallery --template-data spec.json --media sheet_01=./sheet_01.webp` (`--template-data` is required on update; `media:<alias>` only substitutes `--media` files passed in that same command — reuse previously uploaded media via canonical `/media/<artifact_id>/<media_id>` paths in `src` or `crop.src`)
- **Python:** `from local_artifacts.templates import render_template, ReviewGallerySpec`
- **Media & State Contract:**
  - Each `GalleryImage` provides **either** `src` (`media:<alias>`, tokenless `/media/<artifact_id>/<media_id>`, `med_<id>`, or raster `data:image/...;base64,...`) **or** `crop` (`{ alias | src, col, row, cols, rows }`) — never both and never external `http(s)` URLs or persisted `?mt=` tokens.
  - Set `review_revision` whenever replacing an item's reviewable image under the same `id` so stale approvals from prior revisions are invalidated symmetrically.
  - Queued review decisions are stored under `state_key` (default `"decisions"`) while preserving sibling artifact state keys, and submitted via `submit_action` (default `"gallery_review_submit"`) as `{ "decisions": [{ "item_id", "decision", "views", "note", "review_revision"?, ...submit_meta }] }`.
  - Per-item `actions: null` (omitted) inherits `spec.actions`; `actions: []` hides review controls for that item.
- **UI & Lightbox:** 3-column mobile thumbnail grid, search (with `-term` exclusions) + configurable `filter_groups` + `My Picks` + `Hidden / Skipped`, detail inspector modal with per-item drafts, debounced note saving, and `requires_views` checkboxes, slim sticky Submit bar locked during host confirmation, and a custom lightbox with tap/pinch zoom (`1x..4x`), smooth 1-finger pan, and an edge-to-edge `100vw × 100dvh` 4-corner expand toggle (filling the full iframe viewport inside host chrome).

## Push Modes: `explicit_submit` vs `debounced_live`

| Mode | When to use | Agent wake trigger |
|---|---|---|
| `explicit_submit` (default) | Reviews, approvals, questionnaires, wizards, forms where the user clicks a button when ready. | Only when `ArtifactBridge.submit(...)` is confirmed by the user. |
| `debounced_live` | Live scratchpads, filters, calculators, interactive configurators where edits should coalesce automatically. | Server-side durable trailing-edge debounce after `debounce_ms` (500–30000 ms, default 2000 ms) of idle draft saves. |

Prefer `explicit_submit` unless the user explicitly wants continuous live updates.

## Mobile-First Design Guidelines

- Design for narrow phone viewports first (360–430 px wide), scaling gracefully to desktop.
- Use `min-height: 100dvh` instead of `100vh` so mobile browser chrome does not clip content.
- Keep `<input>`, `<select>`, and `<textarea>` font sizes at **>= 16px** (`1rem`) to prevent unwanted iOS Safari auto-zoom on focus.
- Respect bottom safe areas with `padding-bottom: env(safe-area-inset-bottom, 0px)`.
- Ensure interactive tap targets are at least `44px` tall.
- Use the theme CSS custom properties provided by `artifact-theme.css` so light and dark modes stay legible automatically.

## Canonical Minimal Example

```html
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>Deployment Checklist</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 1rem 1rem calc(1rem + env(safe-area-inset-bottom, 0px));
      min-height: 100dvh;
      font-family: system-ui, -apple-system, sans-serif;
      background: var(--la-bg, #0f172a);
      color: var(--la-text, #e2e8f0);
    }
    .card {
      max-width: 640px;
      margin: 0 auto;
      padding: 1.25rem;
      border-radius: 12px;
      background: var(--la-surface, #1e293b);
      border: 1px solid var(--la-border, #334155);
    }
    label { display: flex; align-items: center; gap: 0.6rem; min-height: 44px; }
    textarea {
      width: 100%;
      min-height: 96px;
      margin-top: 0.75rem;
      padding: 0.75rem;
      font-size: 16px;
      border-radius: 8px;
      border: 1px solid var(--la-border, #475569);
      background: var(--la-surface-2, #0f172a);
      color: inherit;
    }
    button {
      margin-top: 0.75rem;
      min-height: 44px;
      padding: 0 1.25rem;
      font-size: 16px;
      font-weight: 600;
      border: 0;
      border-radius: 8px;
      cursor: pointer;
      background: var(--la-accent, #3b82f6);
      color: var(--la-accent-text, #fff);
    }
    .reply {
      margin-top: 1rem;
      padding: 0.75rem;
      border-radius: 8px;
      background: rgba(59, 130, 246, 0.14);
      display: none;
    }
  </style>
</head>
<body>
  <main class="card">
    <h1>Release Sign-Off</h1>
    <label><input type="checkbox" id="tests-ok"> Tests passed</label>
    <label><input type="checkbox" id="docs-ok"> Docs updated</label>
    <textarea id="notes" placeholder="Optional notes for the agent..."></textarea>
    <button type="button" id="submit-btn">Send Review</button>
    <div id="agent-reply" class="reply"></div>
  </main>
  <script>
    (function () {
      const bridge = window.ArtifactBridge;
      const testsEl = document.getElementById("tests-ok");
      const docsEl = document.getElementById("docs-ok");
      const notesEl = document.getElementById("notes");
      const btn = document.getElementById("submit-btn");
      const replyEl = document.getElementById("agent-reply");

      function applyState(state) {
        testsEl.checked = Boolean(state.testsOk);
        docsEl.checked = Boolean(state.docsOk);
        notesEl.value = typeof state.notes === "string" ? state.notes : "";
      }

      function currentState() {
        return {
          testsOk: testsEl.checked,
          docsOk: docsEl.checked,
          notes: notesEl.value,
        };
      }

      applyState(bridge.getState());

      function markChanged() {
        bridge.setDirty(true);
        bridge.saveState(currentState(), { merge: true }).then(() => {
          bridge.setDirty(false);
        }).catch(() => {});
      }

      testsEl.addEventListener("change", markChanged);
      docsEl.addEventListener("change", markChanged);
      notesEl.addEventListener("input", markChanged);

      btn.addEventListener("click", async function () {
        btn.disabled = true;
        try {
          const state = currentState();
          await bridge.submit("submit_review", state, { state });
          bridge.setDirty(false);
          bridge.notify("Review sent to agent.", "success");
        } catch (err) {
          bridge.notify("Could not send review: " + (err && err.message ? err.message : err), "error");
        } finally {
          btn.disabled = false;
        }
      });

      bridge.onStateChanged(function (evt) {
        if (evt && evt.state) applyState(evt.state);
      });

      bridge.onHostMessage(function (msg) {
        if (msg && msg.type === "agent_reply" && msg.message) {
          replyEl.textContent = msg.message;
          replyEl.style.display = "block";
        }
      });

      bridge.ready();
    })();
  </script>
</body>
</html>
```
