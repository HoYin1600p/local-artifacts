#!/usr/bin/env bash
set -euo pipefail

# Turnkey Linux systemd + optional Tailscale Serve installer for local-artifacts.
# Non-destructive: preserves /var/lib/local-artifacts on uninstall and refuses to
# overwrite an occupied Tailscale Serve HTTPS port. Never enables Tailscale Funnel.

INSTALL_DIR="/opt/local-artifacts"
SERVICE_USER="local-artifacts"
PYTHON_BIN="python3"
PORT="8195"
PORT_EXPLICIT=0
PUBLIC_URL=""
PUBLIC_URL_EXPLICIT=0
ALLOWED_TAILSCALE_USERS=""
CONFIGURE_TAILSCALE=0
TAILSCALE_HTTPS_PORT="443"
CLIENT_ID="workstation-1"
CLIENT_ID_EXPLICIT=0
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
  --python <path>                Python 3.11+ interpreter to create the virtualenv (default: python3)
  --port <port>                  Local loopback port (default: 8195)
  --public-url <url>             Public HTTPS base URL (auto-detected with --configure-tailscale)
  --allowed-tailscale-users <csv> Comma-separated Tailscale logins allowed in tailscale_header mode
                                 (auto-detected from tailscale status --json with --configure-tailscale;
                                 use '*' to explicitly allow all tailnet users)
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
        --python)
            require_arg "$1" "$#"
            PYTHON_BIN="$2"
            shift 2
            ;;
        --port)
            require_arg "$1" "$#"
            PORT="$2"
            PORT_EXPLICIT=1
            shift 2
            ;;
        --public-url)
            require_arg "$1" "$#"
            PUBLIC_URL="${2%/}"
            PUBLIC_URL_EXPLICIT=1
            shift 2
            ;;
        --allowed-tailscale-users)
            require_arg "$1" "$#"
            ALLOWED_TAILSCALE_USERS="$2"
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
            CLIENT_ID_EXPLICIT=1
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

validate_safe_value() {
    local label="$1"
    local val="$2"
    "${PYTHON_BIN}" -c '
import sys

label, val = sys.argv[1], sys.argv[2]
if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val):
    raise SystemExit(f"{label} must not contain control characters or newlines")
if any(ch.isspace() for ch in val):
    raise SystemExit(f"{label} must not contain whitespace")
if any(ch in ("\"", "\x27", "\\") for ch in val):
    raise SystemExit(f"{label} must not contain quotes or backslashes")
' "${label}" "${val}"
}

validate_public_url() {
    local url="$1"
    "${PYTHON_BIN}" -c '
import sys
from urllib.parse import urlsplit

url = sys.argv[1]
if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
    raise SystemExit("URL must not contain control characters or newlines")
if any(ch.isspace() for ch in url):
    raise SystemExit("URL must not contain whitespace")
if any(ch in ("\"", "\x27", "\\") for ch in url):
    raise SystemExit("URL must not contain quotes or backslashes")
parsed = urlsplit(url)
if parsed.scheme not in ("http", "https") or not parsed.netloc:
    raise SystemExit(f"URL must use http:// or https:// scheme with a host: {url!r}")
' "${url}"
}

normalize_allowed_users() {
    local raw="$1"
    "${PYTHON_BIN}" -c '
import sys

raw = sys.argv[1]
items = []
for part in raw.split(","):
    entry = part.strip().lower()
    if not entry:
        continue
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in entry):
        raise SystemExit("Allowed Tailscale user must not contain control characters or newlines")
    if any(ch.isspace() for ch in entry):
        raise SystemExit(f"Allowed Tailscale user must not contain whitespace: {entry!r}")
    if any(ch in ("\"", "\x27", "\\") for ch in entry):
        raise SystemExit(f"Allowed Tailscale user must not contain quotes or backslashes: {entry!r}")
    if entry not in items:
        items.append(entry)
print(",".join(items))
' "${raw}"
}

command -v "${PYTHON_BIN}" >/dev/null 2>&1 || die "Python interpreter not found: ${PYTHON_BIN} (Python 3.11+ required)."

validate_safe_value "--install-dir" "${INSTALL_DIR}" || die "Invalid --install-dir: ${INSTALL_DIR}"

if [[ -n "${ALLOWED_TAILSCALE_USERS}" ]]; then
    ALLOWED_TAILSCALE_USERS="$(normalize_allowed_users "${ALLOWED_TAILSCALE_USERS}")" || die "Invalid --allowed-tailscale-users: ${ALLOWED_TAILSCALE_USERS}"
fi

if [[ -n "${PUBLIC_URL}" ]]; then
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

"${PYTHON_BIN}" - <<'PY' || die "Python 3.11+ is required (use --python <path> to select one)."
import sys
if sys.version_info < (3, 11):
    raise SystemExit(f"Found Python {sys.version_info.major}.{sys.version_info.minor}, need >= 3.11")
PY

if (( DRY_RUN == 0 )); then
    command -v systemctl >/dev/null 2>&1 || die "systemctl is required to install and manage ${UNIT_NAME}."
    "${PYTHON_BIN}" -c 'import venv, ensurepip' >/dev/null 2>&1 \
        || die "${PYTHON_BIN} is missing venv/ensurepip. Install python3-venv (or pass --python <path>)."
fi

[[ -f "${SRC_DIR}/pyproject.toml" ]] || die "Missing ${SRC_DIR}/pyproject.toml"
[[ -f "${UNIT_TEMPLATE}" ]] || die "Missing systemd unit template: ${UNIT_TEMPLATE}"
[[ -f "${VENDOR_VERIFY_SCRIPT}" ]] || die "Missing vendor verification script: ${VENDOR_VERIFY_SCRIPT}"

get_tailscale_status_json() {
    command -v tailscale >/dev/null 2>&1 || die "tailscale CLI is required when using --configure-tailscale."
    local status_json
    if ! status_json="$(tailscale status --json)"; then
        die "tailscaled appears offline or unreachable ('tailscale status --json' failed). Start tailscaled and run 'tailscale up'."
    fi
    "${PYTHON_BIN}" -c '
import json, sys
raw = sys.argv[1]
try:
    data = json.loads(raw)
except json.JSONDecodeError as exc:
    raise SystemExit(f"Invalid JSON from tailscale status --json: {exc}")
if not isinstance(data, dict):
    raise SystemExit("Unexpected non-object JSON from tailscale status --json")
state = str(data.get("BackendState") or "")
if state and state != "Running":
    raise SystemExit(f"tailscaled is not running (BackendState={state!r}). Run \"tailscale up\" first.")
' "${status_json}" || die "tailscaled is offline or returned invalid status."
    printf '%s' "${status_json}"
}

detect_tailscale_dns() {
    local status_json="$1"
    "${PYTHON_BIN}" -c '
import json, sys
data = json.loads(sys.argv[1])
dns = (data.get("Self") or {}).get("DNSName", "").strip().rstrip(".")
if not dns:
    raise SystemExit("Could not detect Self.DNSName from tailscale status --json")
print(dns)
' "${status_json}"
}

detect_tailscale_login() {
    local status_json="$1"
    "${PYTHON_BIN}" -c '
import json, sys
data = json.loads(sys.argv[1])
self_info = data.get("Self") or {}
uid = self_info.get("UserID")
users = data.get("User") or {}
login = ""
if uid is not None:
    uobj = users.get(str(uid)) or {}
    login = str(uobj.get("LoginName") or "").strip().lower()
if not login:
    raise SystemExit("Could not detect LoginName from tailscale status --json (Self.UserID -> User[uid].LoginName)")
print(login)
' "${status_json}"
}

check_tailscale_serve_port() {
    local expected_dns="$1"
    local https_port="$2"
    local backend_url="$3"
    local serve_json
    if ! serve_json="$(tailscale serve status --json)"; then
        echo "ERROR: tailscale serve status --json failed" >&2
        return 1
    fi
    "${PYTHON_BIN}" -c '
import json, sys

raw, dns, port, backend = sys.argv[1], sys.argv[2].lower().rstrip("."), sys.argv[3], sys.argv[4].rstrip("/")
try:
    data = json.loads(raw)
except json.JSONDecodeError as exc:
    print(f"INVALID_JSON:{exc}", file=sys.stderr)
    sys.exit(1)
if not isinstance(data, dict):
    print("INVALID_JSON:expected object", file=sys.stderr)
    sys.exit(1)

def norm_target(val: str) -> str:
    return val.strip().rstrip("/").lower()

# Verify Funnel is NOT enabled on this port anywhere in AllowFunnel.
allow_funnel = data.get("AllowFunnel") or {}
if not isinstance(allow_funnel, dict):
    print("INVALID_JSON:AllowFunnel must be object", file=sys.stderr)
    sys.exit(1)
for host_key, enabled in allow_funnel.items():
    if enabled and str(host_key).lower().endswith(f":{port}"):
        print(f"FUNNEL_ENABLED:{host_key}")
        sys.exit(2)

tcp = data.get("TCP") or {}
if not isinstance(tcp, dict):
    print("INVALID_JSON:TCP must be object", file=sys.stderr)
    sys.exit(1)
tcp_cfg = tcp.get(str(port))

# Inspect Web handlers for occupied HTTPS port.
web = data.get("Web") or {}
if not isinstance(web, dict):
    print("INVALID_JSON:Web must be object", file=sys.stderr)
    sys.exit(1)
target_suffix = f":{port}"
for host_key, cfg in web.items():
    key_lower = str(host_key).lower()
    if key_lower == f"{dns}:{port}" or key_lower.endswith(target_suffix):
        handlers = (cfg or {}).get("Handlers") or {}
        root = handlers.get("/") or {}
        proxy = root.get("Proxy", "")
        if proxy and norm_target(proxy) == norm_target(backend):
            if tcp_cfg is not None and not (isinstance(tcp_cfg, dict) and tcp_cfg.get("HTTPS") is True and len(tcp_cfg) == 1):
                print(f"OCCUPIED:TCP:{port}:{tcp_cfg}")
                sys.exit(3)
            print("ALREADY_CONFIGURED")
            sys.exit(0)
        print(f"OCCUPIED:{host_key}:{proxy or handlers}")
        sys.exit(3)

# Inspect raw TCP handlers for occupied port without a matching Web handler.
if str(port) in {str(k) for k in tcp.keys()}:
    print(f"OCCUPIED:TCP:{port}:{tcp_cfg}")
    sys.exit(3)

print("FREE")
' "${serve_json}" "${expected_dns}" "${https_port}" "${backend_url}"
}

verify_funnel_disabled() {
    local https_port="$1"
    local serve_json
    if ! serve_json="$(tailscale serve status --json)"; then
        die "Failed to verify Funnel status ('tailscale serve status --json' failed)."
    fi
    "${PYTHON_BIN}" -c '
import json, sys
raw = sys.argv[1]
try:
    data = json.loads(raw)
except json.JSONDecodeError as exc:
    raise SystemExit(f"Invalid JSON from tailscale serve status --json: {exc}")
if not isinstance(data, dict):
    raise SystemExit("Unexpected non-object JSON from tailscale serve status --json")
port = sys.argv[2]
allow_funnel = data.get("AllowFunnel") or {}
if not isinstance(allow_funnel, dict):
    raise SystemExit("Unexpected AllowFunnel structure in tailscale serve status --json")
for host_key, enabled in allow_funnel.items():
    if enabled and str(host_key).lower().endswith(f":{port}"):
        raise SystemExit(f"Tailscale Funnel is unexpectedly enabled on {host_key}")
' "${serve_json}" "${https_port}"
}

TAILSCALE_DNS=""
TS_STATUS_JSON=""
if (( CONFIGURE_TAILSCALE == 1 )); then
    if (( DRY_RUN == 1 )) && ! command -v tailscale >/dev/null 2>&1; then
        TAILSCALE_DNS="your-server.your-tailnet.ts.net"
        log "[dry-run] tailscale CLI not found; using placeholder ${TAILSCALE_DNS}"
        if [[ -z "${ALLOWED_TAILSCALE_USERS}" ]]; then
            ALLOWED_TAILSCALE_USERS="owner@example.com"
            log "[dry-run] Would auto-detect LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS from 'tailscale status --json'"
        fi
    else
        TS_STATUS_JSON="$(get_tailscale_status_json)"
        TAILSCALE_DNS="$(detect_tailscale_dns "${TS_STATUS_JSON}")"
        validate_safe_value "Tailscale DNSName" "${TAILSCALE_DNS}" || die "Invalid Tailscale DNSName detected: ${TAILSCALE_DNS}"
        if [[ -z "${ALLOWED_TAILSCALE_USERS}" ]]; then
            DETECTED_LOGIN="$(detect_tailscale_login "${TS_STATUS_JSON}")" || die "Could not auto-detect Tailscale login; pass --allowed-tailscale-users <login>."
            ALLOWED_TAILSCALE_USERS="$(normalize_allowed_users "${DETECTED_LOGIN}")" || die "Invalid detected Tailscale login: ${DETECTED_LOGIN}"
            log "Auto-detected Tailscale login for allowlist: ${ALLOWED_TAILSCALE_USERS}"
        fi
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

validate_public_url "${PUBLIC_URL}" || die "Invalid PUBLIC_URL: ${PUBLIC_URL}"

AUTH_MODE="bearer_only"
if (( CONFIGURE_TAILSCALE == 1 )); then
    AUTH_MODE="tailscale_header"
elif [[ "${PUBLIC_URL}" == http://127.0.0.1* || "${PUBLIC_URL}" == http://localhost* ]]; then
    AUTH_MODE="none"
fi

if [[ "${AUTH_MODE}" == "tailscale_header" && -z "${ALLOWED_TAILSCALE_USERS}" ]]; then
    die "LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS is required in tailscale_header mode (fails closed). Pass --allowed-tailscale-users <login1,login2> (or '*' to explicitly allow everyone on the tailnet)."
fi

check_existing_env_drift() {
    local env_path="$1"
    local req_port="$2"
    local req_url="$3"
    local port_explicit="$4"
    local url_explicit="$5"
    local auth_mode="$6"
    "${PYTHON_BIN}" - "${env_path}" "${req_port}" "${req_url}" "${port_explicit}" "${url_explicit}" "${auth_mode}" <<'PY'
import sys
from pathlib import Path

env_path, req_port, req_url, port_explicit, url_explicit, auth_mode = sys.argv[1:7]
vals: dict[str, str] = {}
for raw_line in Path(env_path).read_text(encoding="utf-8", errors="replace").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    k = k.strip()
    v = v.strip().strip('"').strip("'")
    vals[k] = v

existing_port = vals.get("LOCAL_ARTIFACTS_BIND_PORT", "")
existing_url = vals.get("LOCAL_ARTIFACTS_PUBLIC_BASE_URL", "").rstrip("/")
existing_allow = vals.get("LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS", "").strip()
existing_auth = vals.get("LOCAL_ARTIFACTS_AUTH_MODE", "").strip().lower()

errors: list[str] = []
if existing_port and existing_port != req_port:
    label = "--port" if port_explicit == "1" else "default port"
    errors.append(
        f"Requested {label} ({req_port}) does not match existing LOCAL_ARTIFACTS_BIND_PORT={existing_port} in {env_path}."
    )
if existing_url and existing_url != req_url.rstrip("/"):
    label = "--public-url" if url_explicit == "1" else "computed public URL"
    errors.append(
        f"Requested {label} ({req_url}) does not match existing LOCAL_ARTIFACTS_PUBLIC_BASE_URL={existing_url} in {env_path}."
    )
if errors:
    raise SystemExit("\n".join(errors) + "\nUpdate server.env or re-run with matching flags.")
if (existing_auth == "tailscale_header" or auth_mode == "tailscale_header") and not existing_allow:
    print(
        f"WARNING: Existing {env_path} has empty LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS; "
        "server startup will fail closed until it is populated.",
        file=sys.stderr,
    )
PY
}

if [[ -f "${ENV_FILE}" && -r "${ENV_FILE}" ]]; then
    check_existing_env_drift "${ENV_FILE}" "${PORT}" "${PUBLIC_URL}" "${PORT_EXPLICIT}" "${PUBLIC_URL_EXPLICIT}" "${AUTH_MODE}" \
        || die "Configuration drift detected against existing ${ENV_FILE}."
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
log "  python:        ${PYTHON_BIN}"
log "  bind:          127.0.0.1:${PORT}"
log "  public-url:    ${PUBLIC_URL}"
log "  auth-mode:     ${AUTH_MODE}"
if [[ "${AUTH_MODE}" == "tailscale_header" ]]; then
    log "  allowed-users: ${ALLOWED_TAILSCALE_USERS}"
fi
log "  client-id:     ${CLIENT_ID}"
log "  data-dir:      ${DATA_DIR}"
log "  env-file:      ${ENV_FILE}"

if (( DRY_RUN == 1 )); then
    log "[dry-run] Would ensure system user '${SERVICE_USER}' exists and resolve its primary group."
    log "[dry-run] Would create Python venv at ${VENV_DIR} with ${PYTHON_BIN} (umask 022) and install '${SRC_DIR}[server]'."
    log "[dry-run] Would chown -R root:<group> ${VENV_DIR}, chmod -R g+rX,o-w, and verify executable as ${SERVICE_USER}."
    log "[dry-run] Would verify vendored assets offline: ${VENV_DIR}/bin/python ${VENDOR_VERIFY_SCRIPT} --verify"
    if [[ ! -f "${ENV_FILE}" ]]; then
        log "[dry-run] Would create ${ENV_FILE} (mode 0640, owned by root:<group>) with generated CSPRNG secrets (incl. scoped agent token for ${CLIENT_ID})."
    else
        log "[dry-run] ${ENV_FILE} already exists; would preserve existing secrets (and append scoped agent token if --client-id is missing from LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS)."
    fi
    log "[dry-run] Would render ${UNIT_TEMPLATE} -> ${UNIT_PATH}"
    log "[dry-run] Would run: systemctl daemon-reload && systemctl enable ${UNIT_NAME} && systemctl restart ${UNIT_NAME}"
    if (( CONFIGURE_TAILSCALE == 1 )); then
        log "[dry-run] Would run: tailscale serve --bg --https=${TAILSCALE_HTTPS_PORT} ${BACKEND_URL}"
        log "[dry-run] Would verify Funnel remains disabled via 'tailscale serve status --json'."
    fi
    exit 0
fi

# 1. Ensure service user exists and resolve primary group
if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
    log "Creating system user '${SERVICE_USER}'..."
    useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
fi
SERVICE_GROUP="$(id -gn "${SERVICE_USER}")"
[[ -n "${SERVICE_GROUP}" ]] || die "Failed to resolve primary group for user '${SERVICE_USER}'."
validate_safe_value "service-group" "${SERVICE_GROUP}" || die "Invalid resolved primary group: ${SERVICE_GROUP}"

# 2. Create venv and install server extra under safe umask
log "Creating virtualenv at ${VENV_DIR} using ${PYTHON_BIN}..."
umask 022
install -d -m 0755 "${INSTALL_DIR}"
"${PYTHON_BIN}" -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/python" -m pip install --upgrade pip
"${VENV_DIR}/bin/pip" install "${SRC_DIR}[server]"
chown -R "root:${SERVICE_GROUP}" "${VENV_DIR}"
chmod -R g+rX,o-w "${VENV_DIR}"

# Verify service user can actually execute the server entrypoint before enabling unit
su -s /bin/sh "${SERVICE_USER}" -c 'test -x "$1"' -- _ "${VENV_DIR}/bin/local-artifacts-server" \
    || die "Service user '${SERVICE_USER}' cannot execute ${VENV_DIR}/bin/local-artifacts-server (check parent directory permissions)."

# 3. Verify vendored assets offline (never hits the network)
log "Verifying vendored assets offline..."
"${VENV_DIR}/bin/python" "${VENDOR_VERIFY_SCRIPT}" --verify

# 4. Create /etc/local-artifacts/server.env if absent (root:<group> 0640, CSPRNG secrets, never echoed)
install -d -m 0750 -o root -g "${SERVICE_GROUP}" "${ENV_DIR}"
if [[ ! -f "${ENV_FILE}" ]]; then
    log "Generating ${ENV_FILE} with separate CSPRNG secrets..."
    (
        umask 077
        "${PYTHON_BIN}" - "${ENV_FILE}" "${PORT}" "${PUBLIC_URL}" "${DATA_DIR}/artifacts.db" "${AUTH_MODE}" "${ALLOWED_TAILSCALE_USERS}" "${CLIENT_ID}" <<'PY'
import os
import secrets
import sys
import tempfile
from pathlib import Path


def atomic_write_text(path: Path, content: str, *, mode: int = 0o640) -> None:
    target = Path(path)
    prev_stat = target.stat() if target.exists() else None
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            if prev_stat is not None and hasattr(os, "fchown"):
                os.fchown(handle.fileno(), prev_stat.st_uid, prev_stat.st_gid)
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
        os.replace(tmp_path, target)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


env_path = Path(sys.argv[1])
port, public_url, db_path, auth_mode, allowed_users, client_id = sys.argv[2:8]

agent_tok = secrets.token_urlsafe(32)
client_agent_tok = secrets.token_urlsafe(32)
admin_tok = secrets.token_urlsafe(32)
csrf_secret = secrets.token_urlsafe(32)
browser_tok = secrets.token_urlsafe(32) if auth_mode == "bearer_only" else ""
bridge_tok = secrets.token_urlsafe(32)

lines = [
    "# Generated by install-server.sh (root:<group>, mode 0640). Do not commit or make world-readable.",
    "LOCAL_ARTIFACTS_BIND_HOST=127.0.0.1",
    f"LOCAL_ARTIFACTS_BIND_PORT={port}",
    "LOCAL_ARTIFACTS_ALLOW_PROXY_BIND=false",
    f"LOCAL_ARTIFACTS_PUBLIC_BASE_URL={public_url}",
    f"LOCAL_ARTIFACTS_DB_PATH={db_path}",
    "LOCAL_ARTIFACTS_SQLITE_SYNCHRONOUS=FULL",
    f"LOCAL_ARTIFACTS_AUTH_MODE={auth_mode}",
    f"LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS={allowed_users}",
    f"LOCAL_ARTIFACTS_AGENT_TOKEN={agent_tok}",
    f"LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS={client_id}:{client_agent_tok}",
    f"LOCAL_ARTIFACTS_ADMIN_TOKEN={admin_tok}",
    f"LOCAL_ARTIFACTS_CSRF_SECRET={csrf_secret}",
    "# Used only when LOCAL_ARTIFACTS_AUTH_MODE=bearer_only (disabled in tailscale_header mode)",
    f"LOCAL_ARTIFACTS_BROWSER_TOKEN={browser_tok}",
    f"LOCAL_ARTIFACTS_BRIDGE_TOKENS={client_id}:{bridge_tok}",
    "",
]
atomic_write_text(env_path, "\n".join(lines), mode=0o640)
PY
    )
    chown "root:${SERVICE_GROUP}" "${ENV_FILE}"
    chmod 0640 "${ENV_FILE}"
    log "Wrote secrets to ${ENV_FILE} (root:${SERVICE_GROUP}, 0640). Read tokens directly with root privileges; do not print into logs."
else
    if (( CLIENT_ID_EXPLICIT == 1 )); then
        "${PYTHON_BIN}" - "${ENV_FILE}" "${CLIENT_ID}" <<'PY'
import os
import secrets
import sys
import tempfile
from pathlib import Path


def atomic_write_text(path: Path, content: str, *, mode: int = 0o640) -> None:
    target = Path(path)
    prev_stat = target.stat() if target.exists() else None
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            if prev_stat is not None and hasattr(os, "fchown"):
                os.fchown(handle.fileno(), prev_stat.st_uid, prev_stat.st_gid)
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
        os.replace(tmp_path, target)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


env_path = Path(sys.argv[1])
client_id = sys.argv[2]
lines = env_path.read_text(encoding="utf-8").splitlines()
key_prefix = "LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS="
found_idx = None
for i, raw in enumerate(lines):
    if raw.strip().startswith(key_prefix):
        found_idx = i
        break

if found_idx is not None:
    raw_val = lines[found_idx].split("=", 1)[1].strip()
    entries = [e.strip() for e in raw_val.split(",") if e.strip()]
    has_client = any(e.split(":", 1)[0].strip() == client_id for e in entries if ":" in e)
    if has_client:
        print("EXISTS")
    else:
        entries.append(f"{client_id}:{secrets.token_urlsafe(32)}")
        lines[found_idx] = f"{key_prefix}{','.join(entries)}"
        atomic_write_text(env_path, "\n".join(lines) + "\n", mode=0o640)
        print("APPENDED")
else:
    lines.append(f"{key_prefix}{client_id}:{secrets.token_urlsafe(32)}")
    atomic_write_text(env_path, "\n".join(lines) + "\n", mode=0o640)
    print("ADDED")
PY
        chown "root:${SERVICE_GROUP}" "${ENV_FILE}"
        chmod 0640 "${ENV_FILE}"
        log "Ensured per-client scoped agent token entry for '${CLIENT_ID}' in ${ENV_FILE} (existing secrets preserved)."
    else
        log "Existing ${ENV_FILE} preserved unchanged."
    fi
fi

# 5. Render, enable, and restart systemd unit
log "Installing systemd unit ${UNIT_PATH}..."
"${PYTHON_BIN}" - "${UNIT_TEMPLATE}" "${UNIT_PATH}" "${SERVICE_USER}" "${SERVICE_GROUP}" "${VENV_DIR}" "${ENV_FILE}" "${DATA_DIR}" <<'PY'
import os
import posixpath
import sys
import tempfile
from pathlib import Path


def atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    target = Path(path)
    prev_stat = target.stat() if target.exists() else None
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            if prev_stat is not None and hasattr(os, "fchown"):
                os.fchown(handle.fileno(), prev_stat.st_uid, prev_stat.st_gid)
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), mode)
        os.replace(tmp_path, target)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def esc_quoted(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def esc_spec(val: str) -> str:
    return val.replace("%", "%%")


tmpl_path, out_path, user, group, venv_dir, env_file, work_dir = sys.argv[1:8]
venv_clean = venv_dir.rstrip("/")
venv_norm = posixpath.normpath(venv_clean) if venv_clean.startswith("/") else venv_clean
if venv_norm == "/home" or venv_norm.startswith("/home/"):
    protect_home = f"ProtectHome=tmpfs\nBindReadOnlyPaths={esc_spec(venv_norm)}"
else:
    protect_home = "ProtectHome=true"

content = Path(tmpl_path).read_text(encoding="utf-8")
rendered = (
    content.replace("@SERVICE_USER@", esc_spec(user))
    .replace("@SERVICE_GROUP@", esc_spec(group))
    .replace("@VENV_DIR@", esc_quoted(venv_clean))
    .replace("@ENV_FILE@", esc_spec(env_file))
    .replace("@WORK_DIR@", esc_spec(work_dir))
    .replace("@PROTECT_HOME_DIRECTIVES@", protect_home)
)
atomic_write_text(Path(out_path), rendered, mode=0o644)
PY
chmod 0644 "${UNIT_PATH}"
systemctl daemon-reload
systemctl enable "${UNIT_NAME}"
systemctl restart "${UNIT_NAME}"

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
log "Next on each workstation: copy the per-client scoped agent token (from LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS) and bridge token (from LOCAL_ARTIFACTS_BRIDGE_TOKENS) for '${CLIENT_ID}' in ${ENV_FILE} — do not distribute the global LOCAL_ARTIFACTS_AGENT_TOKEN — then run:"
log "  local-artifacts setup --url ${PUBLIC_URL} --client-id ${CLIENT_ID}"
log "  # Or non-interactively using chmod-600 files:"
log "  local-artifacts setup --url ${PUBLIC_URL} --client-id ${CLIENT_ID} --token-file <agent-token-file> --bridge-token-file <bridge-token-file>"
