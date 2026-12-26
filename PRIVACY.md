# Privacy Policy

**`local-artifacts` is 100% self-hosted software.** The project maintainers do not operate a hosted service, collect telemetry, or receive any data from your installation.

## Data Processed by Your Instance

When you deploy `local-artifacts` on your own server and workstation, your instance processes only the data you and your local agents submit to it:

- **Artifacts & versions:** HTML documents, metadata, titles, and revision history stored in your server's local SQLite database.
- **Media attachments:** Images, video, and audio files uploaded to your server's local media storage directory.
- **Interaction state & events:** Draft state snapshots, form submissions, and delivery acknowledgments stored locally on your server and workstation bridge SQLite database.
- **Authentication secrets:** Admin, browser, CSRF, bridge, and agent tokens read from your own environment variables and local config files. Tokens are never transmitted to third parties or written to logs.

## Network Boundaries

- All traffic stays between your own server, workstation bridge, and browser clients (recommended over a private Tailscale tailnet with zero public internet exposure).
- `local-artifacts` includes no analytics, crash reporting, advertising SDKs, or outbound telemetry calls.
- Sandboxed artifact iframes enforce strict Content Security Policy and opaque-origin isolation with no direct cookie or credential access.

## Data Retention & Deletion

You own and control all stored data. You can archive or permanently delete artifacts and media attachments at any time through the web viewer, CLI, or MCP tools, or remove the local database and media directories directly on your host.

## Questions

Open an issue at <https://github.com/HoYin1600p/local-artifacts/issues>.
