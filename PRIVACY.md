# Privacy Policy

**`local-artifacts` is self-hosted software.** The project maintainers do not operate a hosted service, collect telemetry, or receive any data from your installation.

## Data Processed by Your Instance

When you deploy `local-artifacts` on your own server and workstation, your instance stores and processes only the data you and your connected agent harnesses submit to it:

- **Artifacts & versions:** HTML documents, metadata, titles, and revision history stored in your server's local SQLite database.
- **Media attachments:** Images, video, and audio files uploaded to your server's local media storage directory.
- **Interaction state & events:** Draft state snapshots, form submissions, and delivery acknowledgments stored locally on your server and workstation bridge SQLite database.
- **Authentication & capability secrets:** Admin, browser, CSRF, bridge, and agent tokens read from your own environment variables and local config files, plus ephemeral media capability tokens (`?mt=`). Secrets are never sent to third parties by `local-artifacts`. Note: in `bearer_only` mode, `?mt=` media capability tokens travel in request URLs, and default Uvicorn access logging records request paths/query strings unless disabled or redacted by your server or reverse proxy.

## Network Boundaries & Connected Agent Harnesses

- Storage and browser-to-server traffic stay between your own server, workstation bridge, and browser clients (recommended over a private Tailscale tailnet with zero public internet exposure).
- **Important:** when an interactive user submission arrives, the local bridge forwards the submission `payload` and `state_snapshot` inside the wake prompt to whichever agent harness you connect (`Antigravity`, `Codex`, or `Hermes`). If that harness uses a hosted model provider, those forwarded prompts are subject to that provider's privacy terms and data retention policy.
- `local-artifacts` itself includes no analytics, crash reporting, advertising SDKs, or outbound telemetry calls.
- Sandboxed artifact iframes enforce strict Content Security Policy and opaque-origin isolation with no direct cookie or credential access.

## Data Retention & Deletion

You own and control all stored data. You can archive or permanently delete artifacts and media attachments at any time through the web viewer, CLI, or MCP tools, or remove the local database and media directories directly on your host.

## Questions

Open an issue at <https://github.com/HoYin1600p/local-artifacts/issues>.
