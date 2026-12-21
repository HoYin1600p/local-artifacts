#!/usr/bin/env bash
set -euo pipefail

# Turnkey Linux systemd + optional Tailscale Serve installer for local-artifacts.
# Non-destructive: preserves /var/lib/local-artifacts on uninstall and refuses to
# overwrite an occupied Tailscale Serve HTTPS port. Never enables Tailscale Funnel.

INSTALL_DIR="/opt/local-artifacts"
SERVICE_USER="local-artifacts"
PORT="8195"
PUBLIC_URL=""
CONFIGURE_TAILSCALE=0
TAILSCALE_HTTPS_PORT="443"
CLIENT_ID="workstation-1"
DRY_RUN=0
UNINSTALL=0

UNIT_NAME="local-artifacts-server.service"
UNIT_PATH="/etc/systemd/system/${UNIT_NAME}"
ENV_DIR="/etc/local-artifacts"
ENV_FILE="${ENV_DIR}/server.env"
DATA_DIR="/var/lib/local-artifacts"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
UNIT_TEMPLATE="${SRC_DIR}/src/local_artifacts/resources/deploy/systemd/local-artifacts-server.service.in"
VENDOR_VERIFY_SCRIPT="${SRC_DIR}/scripts/bundle_vendor.py"

usage() {
    cat <<'EOF'
Usage: install-server.sh [options]

Options:
  --install-dir <path>           Installation directory for virtualenv (default: /opt/local-artifacts)
  --user <name>                  System user owning the service (default: local-artifacts)
  --port <port>                  Local loopback port (default: 8195)
  --public-url <url>             Public HTTPS base URL (auto-detected with --configure-tailscale)
  --configure-tailscale          Configure Tailscale Serve (never Funnel) and auto-detect DNS name
  --tailscale-https-port <port>  HTTPS port for Tailscale Serve (default: 443)
  --client-id <id>               Initial bridge client_id in server.env (default: workstation-1)
  --dry-run                      Print actions without modifying the system
  --uninstall                    Remove systemd unit (preserves /var/lib/local-artifacts data)
  -h, --help                     Show this help message
EOF
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

log() {
    printf '[install-server] %s\n' "$*"
}

validate_port() {
    local name="$1"
    local val="$2"
    [[ "${val}" =~ ^[0-9]+$ ]] || die "Invalid ${name}: ${val} (must be 1..65535)"
    if (( val < 1 || val > 65535 )); then
        die "Invalid ${name}: ${val} (must be 1..65535)"
    fi
}

require_arg() {
    local flag="$1"
    local count="$2"
    (( count >= 2 )) || die "Missing value for ${flag}"
}

while (( $# > 0 )); do
    case "$1" in
        --install-dir)
            require_arg "$1" "$#"
            INSTALL_DIR="$2"
            shift 2
            ;;
        --user)
            require_arg "$1" "$#"
            SERVICE_USER="$2"
            shift 2
            ;;
        --port)
            require_arg "$1" "$#"
            PORT="$2"
            shift 2
            ;;
        --public-url)
            require_arg "$1" "$#"
            PUBLIC_URL="${2%/}"
            shift 2
            ;;
        --configure-tailscale)
            CONFIGURE_TAILSCALE=1
            shift
            ;;
        --tailscale-https-port)
            require_arg "$1" "$#"
            TAILSCALE_HTTPS_PORT="$2"
            shift 2
            ;;
        --client-id)
            require_arg "$1" "$#"
            CLIENT_ID="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1"
            ;;
    esac
done

validate_port "--port" "${PORT}"
validate_port "--tailscale-https-port" "${TAILSCALE_HTTPS_PORT}"
[[ -n "${SERVICE_USER}" ]] || die "--user must not be empty"
[[ "${SERVICE_USER}" =~ ^[a-zA-Z0-9._-]+$ ]] || die "Invalid --user: ${SERVICE_USER}"
[[ -n "${CLIENT_ID}" ]] || die "--client-id must not be empty"
[[ "${CLIENT_ID}" =~ ^[a-zA-Z0-9._-]+$ ]] || die "Invalid --client-id: ${CLIENT_ID}"
[[ "${INSTALL_DIR}" == /* ]] || die "--install-dir must be an absolute path"

validate_public_url() {
    local url="$1"
    python3 -c '
import sys
from urllib.parse import urlsplit

url = sys.argv[1]
if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
    raise SystemExit("URL must not contain control characters or newlines")
parsed = urlsplit(url)
if parsed.scheme not in ("http", "https") or not parsed.netloc:
    raise SystemExit(f"URL must use http:// or https:// scheme with a host: {url!r}")
' "${url}"
}

if [[ -n "${PUBLIC_URL}" ]]; then
    command -v python3 >/dev/null 2>&1 || die "python3 is required (Python 3.11+)."
    validate_public_url "${PUBLIC_URL}" || die "Invalid --public-url: ${PUBLIC_URL}"
fi

if (( DRY_RUN == 0 )) && [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    die "Please run as root (or pass --dry-run to preview actions)."
fi

VENV_DIR="${INSTALL_DIR%/}/.venv"

if (( UNINSTALL == 1 )); then
    log "Uninstalling ${UNIT_NAME} (data in ${DATA_DIR} will be preserved)..."
    if (( DRY_RUN == 1 )); then
        log "[dry-run] Would run: systemctl disable --now ${UNIT_NAME}"
        log "[dry-run] Would remove: ${UNIT_PATH}"
        log "[dry-run] Would run: systemctl daemon-reload"
    else
        if command -v systemctl >/dev/null 2>&1; then
            systemctl disable --now "${UNIT_NAME}" 2>/dev/null || true
        fi
        rm -f "${UNIT_PATH}"
        if command -v systemctl >/dev/null 2>&1; then
            systemctl daemon-reload
        fi
    fi
    log "Uninstall complete. Preserved user data at ${DATA_DIR} and secrets at ${ENV_FILE}."
    log "Note: remove any Tailscale Serve mapping manually if no longer needed (tailscale serve status)."
    exit 0
fi

command -v python3 >/dev/null 2>&1 || die "python3 is required (Python 3.11+)."
python3 - <<'PY' || die "Python 3.11+ is required."
import sys
if sys.version_info < (3, 11):
    raise SystemExit(f"Found Python {sys.version_info.major}.{sys.version_info.minor}, need >= 3.11")
PY

[[ -f "${SRC_DIR}/pyproject.toml" ]] || die "Missing ${SRC_DIR}/pyproject.toml"
[[ -f "${UNIT_TEMPLATE}" ]] || die "Missing systemd unit template: ${UNIT_TEMPLATE}"
[[ -f "${VENDOR_VERIFY_SCRIPT}" ]] || die "Missing vendor verification script: ${VENDOR_VERIFY_SCRIPT}"

detect_tailscale_dns() {
    command -v tailscale >/dev/null 2>&1 || die "tailscale CLI is required when using --configure-tailscale."
    local status_json
    status_json="$(tailscale status --json)"
    python3 -c '
import json, sys
data = json.loads(sys.argv[1])
dns = (data.get("Self") or {}).get("DNSName", "").strip().rstrip(".")
if not dns:
    raise SystemExit("Could not detect Self.DNSName from tailscale status --json")
print(dns)
' "${status_json}"
}

check_tailscale_serve_port() {
    local expected_dns="$1"
    local https_port="$2"
    local backend_url="$3"
    local serve_json
    serve_json="$(tailscale serve status --json 2>/dev/null || echo '{}')"
    python3 -c '
import json, sys

raw, dns, port, backend = sys.argv[1], sys.argv[2].lower().rstrip("."), sys.argv[3], sys.argv[4].rstrip("/")
data = json.loads(raw or "{}")

def norm_target(val: str) -> str:
    return val.strip().rstrip("/").lower()

# Verify Funnel is NOT enabled on this port anywhere in AllowFunnel.
allow_funnel = data.get("AllowFunnel") or {}
for host_key, enabled in allow_funnel.items():
    if enabled and str(host_key).lower().endswith(f":{port}"):
        print(f"FUNNEL_ENABLED:{host_key}")
        sys.exit(2)

# Inspect Web handlers for occupied HTTPS port.
web = data.get("Web") or {}
target_suffix = f":{port}"
for host_key, cfg in web.items():
    key_lower = str(host_key).lower()
    if key_lower == f"{dns}:{port}" or key_lower.endswith(target_suffix):
        handlers = (cfg or {}).get("Handlers") or {}
        root = handlers.get("/") or {}
        proxy = root.get("Proxy", "")
        if proxy and norm_target(proxy) == norm_target(backend):
            print("ALREADY_CONFIGURED")
            sys.exit(0)
        print(f"OCCUPIED:{host_key}:{proxy or handlers}")
        sys.exit(3)

print("FREE")
' "${serve_json}" "${expected_dns}" "${https_port}" "${backend_url}"
}

verify_funnel_disabled() {
    local https_port="$1"
    local serve_json
    serve_json="$(tailscale serve status --json 2>/dev/null || echo '{}')"
    python3 -c '
import json, sys
data = json.loads(sys.argv[1] or "{}")
port = sys.argv[2]
allow_funnel = data.get("AllowFunnel") or {}
for host_key, enabled in allow_funnel.items():
    if enabled and str(host_key).lower().endswith(f":{port}"):
        raise SystemExit(f"Tailscale Funnel is unexpectedly enabled on {host_key}")
' "${serve_json}" "${https_port}"
}

TAILSCALE_DNS=""
if (( CONFIGURE_TAILSCALE == 1 )); then
    if (( DRY_RUN == 1 )) && ! command -v tailscale >/dev/null 2>&1; then
        TAILSCALE_DNS="your-server.your-tailnet.ts.net"
        log "[dry-run] tailscale CLI not found; using placeholder ${TAILSCALE_DNS}"
    else
        TAILSCALE_DNS="$(detect_tailscale_dns)"
    fi
    if [[ -z "${PUBLIC_URL}" ]]; then
        if [[ "${TAILSCALE_HTTPS_PORT}" == "443" ]]; then
            PUBLIC_URL="https://${TAILSCALE_DNS}"
        else
            PUBLIC_URL="https://${TAILSCALE_DNS}:${TAILSCALE_HTTPS_PORT}"
        fi
    fi
elif [[ -z "${PUBLIC_URL}" ]]; then
    PUBLIC_URL="http://127.0.0.1:${PORT}"
fi

AUTH_MODE="bearer_only"
if (( CONFIGURE_TAILSCALE == 1 )); then
    AUTH_MODE="tailscale_header"
elif [[ "${PUBLIC_URL}" == http://127.0.0.1* || "${PUBLIC_URL}" == http://localhost* ]]; then
    AUTH_MODE="none"
fi

BACKEND_URL="http://127.0.0.1:${PORT}"

if (( CONFIGURE_TAILSCALE == 1 )); then
    if (( DRY_RUN == 1 )) && ! command -v tailscale >/dev/null 2>&1; then
        log "[dry-run] Would inspect 'tailscale serve status --json' for HTTPS port ${TAILSCALE_HTTPS_PORT}"
    else
        set +e
        SERVE_CHECK="$(check_tailscale_serve_port "${TAILSCALE_DNS}" "${TAILSCALE_HTTPS_PORT}" "${BACKEND_URL}")"
        SERVE_RC=$?
        set -e
        if (( SERVE_RC == 2 )); then
            die "Tailscale Funnel appears enabled on port ${TAILSCALE_HTTPS_PORT} (${SERVE_CHECK}). Refusing to proceed; disable Funnel first or choose --tailscale-https-port 8443."
        elif (( SERVE_RC == 3 )); then
            die "Tailscale Serve HTTPS port ${TAILSCALE_HTTPS_PORT} is already occupied (${SERVE_CHECK}). Refusing to overwrite. Re-run with --tailscale-https-port 8443."
        elif (( SERVE_RC != 0 )); then
            die "Failed to inspect tailscale serve status."
        fi
    fi
fi

log "Configuration summary:"
log "  install-dir:   ${INSTALL_DIR}"
log "  service-user:  ${SERVICE_USER}"
log "  bind:          127.0.0.1:${PORT}"
log "  public-url:    ${PUBLIC_URL}"
log "  auth-mode:     ${AUTH_MODE}"
log "  client-id:     ${CLIENT_ID}"
log "  data-dir:      ${DATA_DIR}"
log "  env-file:      ${ENV_FILE}"

if (( DRY_RUN == 1 )); then
    log "[dry-run] Would ensure system user '${SERVICE_USER}' exists."
    log "[dry-run] Would create Python venv at ${VENV_DIR} and install '${SRC_DIR}[server]'."
    log "[dry-run] Would verify vendored assets offline: ${VENV_DIR}/bin/python ${VENDOR_VERIFY_SCRIPT} --verify"
    if [[ ! -f "${ENV_FILE}" ]]; then
        log "[dry-run] Would create ${ENV_FILE} (mode 0600, owned by ${SERVICE_USER}) with generated CSPRNG secrets."
    else
        log "[dry-run] ${ENV_FILE} already exists; would preserve it unchanged."
    fi
    log "[dry-run] Would render ${UNIT_TEMPLATE} -> ${UNIT_PATH}"
    log "[dry-run] Would run: systemctl daemon-reload && systemctl enable --now ${UNIT_NAME}"
    if (( CONFIGURE_TAILSCALE == 1 )); then
        log "[dry-run] Would run: tailscale serve --bg --https=${TAILSCALE_HTTPS_PORT} ${BACKEND_URL}"
        log "[dry-run] Would verify Funnel remains disabled via 'tailscale serve status --json'."
    fi
    exit 0
fi

# 1. Ensure service user exists
if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
    log "Creating system user '${SERVICE_USER}'..."
    useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

# 2. Create venv and install server extra
log "Creating virtualenv at ${VENV_DIR}..."
install -d -m 0755 "${INSTALL_DIR}"
python3 -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/python" -m pip install --upgrade pip
"${VENV_DIR}/bin/pip" install "${SRC_DIR}[server]"

# 3. Verify vendored assets offline (never hits the network)
log "Verifying vendored assets offline..."
"${VENV_DIR}/bin/python" "${VENDOR_VERIFY_SCRIPT}" --verify

# 4. Create /etc/local-artifacts/server.env if absent (0600, CSPRNG secrets, never echoed)
install -d -m 0750 -o root -g "${SERVICE_USER}" "${ENV_DIR}"
if [[ ! -f "${ENV_FILE}" ]]; then
    log "Generating ${ENV_FILE} with separate CSPRNG secrets..."
    (
        umask 077
        python3 - "${ENV_FILE}" "${PORT}" "${PUBLIC_URL}" "${DATA_DIR}/artifacts.db" "${AUTH_MODE}" "${CLIENT_ID}" <<'PY'
import secrets
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
port, public_url, db_path, auth_mode, client_id = sys.argv[2:7]

agent_tok = secrets.token_urlsafe(32)
admin_tok = secrets.token_urlsafe(32)
csrf_secret = secrets.token_urlsafe(32)
browser_tok = secrets.token_urlsafe(32) if auth_mode == "bearer_only" else ""
bridge_tok = secrets.token_urlsafe(32)

lines = [
    "# Generated by install-server.sh (mode 0600). Do not commit or make world-readable.",
    "LOCAL_ARTIFACTS_BIND_HOST=127.0.0.1",
    f"LOCAL_ARTIFACTS_BIND_PORT={port}",
    "LOCAL_ARTIFACTS_ALLOW_PROXY_BIND=false",
    f"LOCAL_ARTIFACTS_PUBLIC_BASE_URL={public_url}",
    f"LOCAL_ARTIFACTS_DB_PATH={db_path}",
    "LOCAL_ARTIFACTS_SQLITE_SYNCHRONOUS=FULL",
    f"LOCAL_ARTIFACTS_AUTH_MODE={auth_mode}",
    "LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS=",
    f"LOCAL_ARTIFACTS_AGENT_TOKEN={agent_tok}",
    f"LOCAL_ARTIFACTS_ADMIN_TOKEN={admin_tok}",
    f"LOCAL_ARTIFACTS_CSRF_SECRET={csrf_secret}",
    "# Used only when LOCAL_ARTIFACTS_AUTH_MODE=bearer_only (disabled in tailscale_header mode)",
    f"LOCAL_ARTIFACTS_BROWSER_TOKEN={browser_tok}",
    f"LOCAL_ARTIFACTS_BRIDGE_TOKENS={client_id}:{bridge_tok}",
    "",
]
env_path.write_text("\n".join(lines), encoding="utf-8")
PY
    )
    chown "${SERVICE_USER}:${SERVICE_USER}" "${ENV_FILE}"
    chmod 0600 "${ENV_FILE}"
    log "Wrote secrets to ${ENV_FILE} (0600). Read tokens directly with root privileges; do not print into logs."
else
    log "Existing ${ENV_FILE} preserved unchanged."
fi

# 5. Render and enable systemd unit
log "Installing systemd unit ${UNIT_PATH}..."
python3 - "${UNIT_TEMPLATE}" "${UNIT_PATH}" "${SERVICE_USER}" "${VENV_DIR}" "${ENV_FILE}" "${DATA_DIR}" <<'PY'
import sys
from pathlib import Path

def esc_quoted(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")

def esc_spec(val: str) -> str:
    return val.replace("%", "%%")

tmpl_path, out_path, user, venv_dir, env_file, work_dir = sys.argv[1:7]
content = Path(tmpl_path).read_text(encoding="utf-8")
rendered = (
    content.replace("@SERVICE_USER@", esc_spec(user))
    .replace("@VENV_DIR@", esc_quoted(venv_dir.rstrip("/")))
    .replace("@ENV_FILE@", esc_spec(env_file))
    .replace("@WORK_DIR@", esc_spec(work_dir))
)
Path(out_path).write_text(rendered, encoding="utf-8")
PY
chmod 0644 "${UNIT_PATH}"
systemctl daemon-reload
systemctl enable --now "${UNIT_NAME}"

# 6. Configure Tailscale Serve non-destructively (never Funnel)
if (( CONFIGURE_TAILSCALE == 1 )); then
    if [[ "${SERVE_CHECK:-FREE}" == "ALREADY_CONFIGURED" ]]; then
        log "Tailscale Serve HTTPS port ${TAILSCALE_HTTPS_PORT} already forwards to ${BACKEND_URL}."
    else
        log "Configuring Tailscale Serve on HTTPS port ${TAILSCALE_HTTPS_PORT} -> ${BACKEND_URL}..."
        tailscale serve --bg --https="${TAILSCALE_HTTPS_PORT}" "${BACKEND_URL}"
    fi
    verify_funnel_disabled "${TAILSCALE_HTTPS_PORT}"
    log "Verified Tailscale Funnel is disabled on port ${TAILSCALE_HTTPS_PORT}."
fi

log "Installation complete!"
log "Server URL: ${PUBLIC_URL}"
log "Verify health: curl -fsS ${BACKEND_URL}/api/v1/health"
log "Next on each workstation: copy the agent & bridge tokens securely from ${ENV_FILE} and run:"
log "  local-artifacts setup --url ${PUBLIC_URL} --client-id ${CLIENT_ID}"
log "  # Or non-interactively using chmod-600 files:"
log "  local-artifacts setup --url ${PUBLIC_URL} --client-id ${CLIENT_ID} --token-file <agent-token-file> --bridge-token-file <bridge-token-file>"
