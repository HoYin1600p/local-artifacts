"""Tests for deployment templates, Docker config, deploy_manager, and repo portability."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from local_artifacts import deploy_manager
from local_artifacts.core.constants import (
    DEFAULT_MAX_ARTIFACT_MEDIA_BYTES,
    DEFAULT_MAX_ARTIFACT_MEDIA_COUNT,
    DEFAULT_MAX_MEDIA_BYTES,
    DEFAULT_MAX_TOTAL_MEDIA_BYTES,
    DEFAULT_MEDIA_TOKEN_TTL_SEC,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_render_systemd_server_unit() -> None:
    rendered = deploy_manager.render_systemd_server_unit(
        service_user="local-artifacts",
        venv_dir="/opt/local-artifacts/.venv",
        env_file="/etc/local-artifacts/server.env",
        work_dir="/var/lib/local-artifacts",
    )
    assert "StateDirectory=local-artifacts" in rendered
    assert "NoNewPrivileges=true" in rendered
    assert "PrivateTmp=true" in rendered
    assert "ProtectSystem=strict" in rendered
    assert "ProtectHome=true" in rendered
    assert "BindReadOnlyPaths=" not in rendered
    assert "User=local-artifacts" in rendered
    assert "Group=local-artifacts" in rendered
    assert 'ExecStart="/opt/local-artifacts/.venv/bin/local-artifacts-server"' in rendered
    assert not re.search(r"@[A-Z_]+@", rendered)


def test_render_systemd_server_unit_service_group_and_protect_home() -> None:
    home_rendered = deploy_manager.render_systemd_server_unit(
        service_user="alice-svc",
        service_group="shared-apps",
        venv_dir="/home/alice/.venv",
    )
    assert "User=alice-svc" in home_rendered
    assert "Group=shared-apps" in home_rendered
    assert "ProtectHome=tmpfs" in home_rendered
    assert "BindReadOnlyPaths=/home/alice/.venv" in home_rendered
    assert "ProtectHome=true" not in home_rendered
    assert not re.search(r"@[A-Z_]+@", home_rendered)

    traversal_rendered = deploy_manager.render_systemd_server_unit(
        service_user="alice-svc",
        venv_dir="/opt/../home/alice/.venv",
    )
    assert "ProtectHome=tmpfs" in traversal_rendered
    assert "BindReadOnlyPaths=/opt/../home/alice/.venv" in traversal_rendered


def test_render_systemd_bridge_unit() -> None:
    rendered = deploy_manager.render_systemd_bridge_unit(
        python_exec="/opt/venv/bin/python",
        config_path="/etc/xdg/local-artifacts/config.toml",
        work_dir="/var/tmp/local-artifacts",
        user_path="/custom/bin:/usr/bin",
    )
    assert 'ExecStart="/opt/venv/bin/python" -m local_artifacts.bridge.main' in rendered
    assert 'Environment="PATH=/custom/bin:/usr/bin"' in rendered
    assert 'Environment="LOCAL_ARTIFACTS_CONFIG=/etc/xdg/local-artifacts/config.toml"' in rendered
    assert "Restart=always" in rendered
    assert not re.search(r"@[A-Z_]+@", rendered)


def test_build_user_path_sanitizes_and_includes_tool_dirs() -> None:
    fake_home = Path("/home/tester")
    built = deploy_manager.build_user_path(
        "/usr/bin:/bad\nentry:/usr/bin:  :/opt/homebrew/bin",
        home=fake_home,
    )
    parts = built.split(":")
    assert "\n" not in built
    assert "entry" not in built
    assert parts.count("/usr/bin") == 1
    assert parts.count("/opt/homebrew/bin") == 1
    for suffix in ("/.local/bin", "/.npm-global/bin", "/.cargo/bin"):
        assert f"/home/tester{suffix}" in parts
    assert "/usr/local/bin" in parts


def test_render_systemd_escapes_quotes_backslashes_and_percent() -> None:
    server_unit = deploy_manager.render_systemd_server_unit(
        service_user="svc",
        venv_dir='/opt/my "app"/100%\\venv',
        env_file="/etc/local-artifacts/100%.env",
        work_dir="/var/lib/100%",
    )
    assert 'ExecStart="/opt/my \\"app\\"/100%%\\\\venv/bin/local-artifacts-server"' in server_unit
    assert "EnvironmentFile=/etc/local-artifacts/100%%.env" in server_unit
    assert "WorkingDirectory=/var/lib/100%%" in server_unit

    bridge_unit = deploy_manager.render_systemd_bridge_unit(
        python_exec='/opt/py "3"/100%\\python',
        config_path='/tmp/a "b"/100%\\config.toml',
        work_dir="/tmp/100%",
    )
    assert 'ExecStart="/opt/py \\"3\\"/100%%\\\\python" -m local_artifacts.bridge.main' in bridge_unit
    assert 'Environment="LOCAL_ARTIFACTS_CONFIG=/tmp/a \\"b\\"/100%%\\\\config.toml"' in bridge_unit
    assert "WorkingDirectory=/tmp/100%%" in bridge_unit


def test_render_launchd_bridge_plist_valid_xml_and_escaped() -> None:
    rendered = deploy_manager.render_launchd_bridge_plist(
        python_exec="/opt/py&bin/python3",
        config_path="/tmp/a<b>c/config.toml",
        stdout_log="/tmp/logs/out.log",
        stderr_log="/tmp/logs/err.log",
        work_dir="/tmp/work",
        user_path="/opt/homebrew/bin:/usr/bin",
    )
    assert not re.search(r"@[A-Z_]+@", rendered)
    root = ET.fromstring(rendered)
    assert root.tag == "plist"
    top_dict = root.find("dict")
    assert top_dict is not None

    children = list(top_dict)
    kv: dict[str, ET.Element] = {}
    for idx in range(0, len(children), 2):
        if children[idx].tag == "key":
            kv[children[idx].text or ""] = children[idx + 1]

    assert kv["RunAtLoad"].tag == "true"
    assert kv["KeepAlive"].tag == "true"
    assert kv["Label"].text == "io.local-artifacts.bridge"
    prog_args = [el.text for el in kv["ProgramArguments"].findall("string")]
    assert prog_args == ["/opt/py&bin/python3", "-m", "local_artifacts.bridge.main"]
    env_children = list(kv["EnvironmentVariables"])
    env_kv = {env_children[i].text: env_children[i + 1].text for i in range(0, len(env_children), 2)}
    assert env_kv["PATH"] == "/opt/homebrew/bin:/usr/bin"


def test_template_rejects_newline_injection() -> None:
    with pytest.raises(ValueError, match="newlines"):
        deploy_manager.render_systemd_server_unit(
            service_user="svc\nExecStart=/bin/sh",
            venv_dir="/opt/venv",
        )


def test_windows_register_bridge_task_ps1_contract() -> None:
    ps1 = REPO_ROOT / "src" / "local_artifacts" / "resources" / "deploy" / "windows" / "register-bridge-task.ps1"
    text = ps1.read_text(encoding="utf-8")
    for expected in (
        "LocalArtifactsBridge",
        "-AtLogOn",
        "RestartCount = 999",
        "PT1M",
        "PT0S",
        "DisallowStartIfOnBatteries = $false",
        "AllowStartIfOnBatteries",
        "pythonw.exe",
        "-m local_artifacts.bridge.main",
        "[switch]$Uninstall",
        "[switch]$Start",
        "[switch]$DryRun",
        "--config",
        "Stop-ScheduledTask",
        "Wait-BridgeProcessExit",
        "Win32_Process",
        "bridge.lock",
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
    ):
        assert expected in text, f"Missing {expected!r} in register-bridge-task.ps1"
    assert "SetEnvironmentVariable" not in text
    assert text.count("Wait-BridgeProcessExit -ConfigPath $ConfigPath -MaxAttempts 25 -SleepMs 200") == 2
    assert "throw " in text and "duplicate instance" in text

    ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh")
    if ps_exe:
        parse_cmd = (
            "$errors = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps1}', [ref]$null, [ref]$errors); "
            "if ($errors.Count -gt 0) { $errors | ForEach-Object { $_.Message }; exit 1 }"
        )
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", parse_cmd],
            check=False,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"PowerShell syntax error: {proc.stdout}\n{proc.stderr}"


def test_docker_compose_loopback_only_publish() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    active_lines = [line for line in compose.splitlines() if not line.strip().startswith("#")]
    active_text = "\n".join(active_lines)
    assert 'LOCAL_ARTIFACTS_BIND_HOST: "0.0.0.0"' in active_text
    assert 'LOCAL_ARTIFACTS_ALLOW_PROXY_BIND: "true"' in active_text
    assert '"127.0.0.1:${LOCAL_ARTIFACTS_BIND_PORT:-8195}:8195"' in active_text
    assert "0.0.0.0:8195:8195" not in active_text
    assert "artifacts_data:/data" in active_text
    assert "env_file:" in active_text
    assert "10001" in compose


def test_dockerfile_non_root_and_vendor_verify() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile
    assert ".[server]" in dockerfile
    assert "bundle_vendor.py --verify" in dockerfile
    assert "python:3.12-slim" in dockerfile
    assert "LOCAL_ARTIFACTS_BIND_PORT" in dockerfile
    assert "127.0.0.1:{port}/api/v1/health" in dockerfile


@pytest.mark.parametrize(
    ("platform_value", "expected_platform", "service_marker"),
    [
        ("win32", "windows", "LocalArtifactsBridge"),
        ("darwin", "macos", "io.local-artifacts.bridge.plist"),
        ("linux", "linux", "local-artifacts-bridge.service"),
    ],
)
def test_install_bridge_dry_run_all_platforms(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    platform_value: str,
    expected_platform: str,
    service_marker: str,
) -> None:
    monkeypatch.setattr(deploy_manager.sys, "platform", platform_value)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)

    res = deploy_manager.install_bridge(
        start=True,
        dry_run=True,
        client_config_path=tmp_path / "config.toml",
    )
    assert res["ok"] is True
    assert res["platform"] == expected_platform
    assert service_marker in res["service_path"]
    assert res["started"] is False
    assert res["dry_run"] is True
    assert isinstance(res["actions"], list) and len(res["actions"]) > 0

    uninst = deploy_manager.install_bridge(
        uninstall=True,
        dry_run=True,
        client_config_path=tmp_path / "config.toml",
    )
    assert uninst["ok"] is True
    assert uninst["platform"] == expected_platform
    assert uninst["uninstalled"] is True


def test_install_bridge_script_cli_dry_run() -> None:
    script = REPO_ROOT / "scripts" / "install-bridge.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--dry-run", "--json"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert "service_path" in payload


def test_install_windows_creates_state_dir_before_register(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "fresh-state"
    assert not state_dir.exists()
    monkeypatch.setattr(deploy_manager.sys, "platform", "win32")
    monkeypatch.setenv("LOCAL_ARTIFACTS_STATE_DIR", str(state_dir))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    captured: dict[str, object] = {}

    def _fake_run(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
        captured["state_dir_existed"] = state_dir.is_dir()
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps({"ok": True, "actions": ["registered"], "started": False}),
            stderr="",
        )

    monkeypatch.setattr(deploy_manager, "_run_cmd", _fake_run)
    res = deploy_manager.install_bridge(
        start=False,
        dry_run=False,
        client_config_path=tmp_path / "custom-config.toml",
    )
    assert res["ok"] is True
    assert captured["state_dir_existed"] is True
    assert "-ConfigPath" in captured["cmd"]  # type: ignore[operator]


def test_run_cmd_uses_utf8_with_replace(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def _fake_subprocess_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(deploy_manager.subprocess, "run", _fake_subprocess_run)
    deploy_manager._run_cmd(["echo", "hi"])
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"


def test_install_macos_polls_bootout_enables_and_hints_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(deploy_manager.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("LOCAL_ARTIFACTS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(deploy_manager.time, "sleep", lambda _s: None)

    calls: list[list[str]] = []

    def _fake_ok(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["launchctl", "print"]:
            return subprocess.CompletedProcess(args=cmd, returncode=113, stdout="", stderr="Could not find service")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(deploy_manager, "_run_cmd", _fake_ok)
    res = deploy_manager.install_bridge(start=True, dry_run=False, client_config_path=tmp_path / "config.toml")
    assert res["ok"] is True
    assert res["started"] is True
    verbs = [c[1] for c in calls if c[0] == "launchctl"]
    assert verbs == ["bootout", "print", "bootstrap", "enable"]

    def _fake_fail(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["launchctl", "bootstrap"]:
            return subprocess.CompletedProcess(args=cmd, returncode=5, stdout="", stderr="Input/output error")
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="")

    monkeypatch.setattr(deploy_manager, "_run_cmd", _fake_fail)
    fail = deploy_manager.install_bridge(start=True, dry_run=False, client_config_path=tmp_path / "config.toml")
    assert fail["ok"] is False
    assert "SSH" in fail["error"] or "GUI" in fail["error"]


def test_install_linux_restarts_and_warns_when_linger_disabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(deploy_manager.sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("LOCAL_ARTIFACTS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("USER", "tester")

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[0] == "loginctl":
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="Linger=no\n", stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(deploy_manager, "_run_cmd", _fake_run)
    res = deploy_manager.install_bridge(start=True, dry_run=False, client_config_path=tmp_path / "config.toml")
    assert res["ok"] is True
    assert res["started"] is True
    assert ["systemctl", "--user", "enable", deploy_manager.LINUX_UNIT_NAME] in calls
    assert ["systemctl", "--user", "restart", deploy_manager.LINUX_UNIT_NAME] in calls
    assert any("loginctl enable-linger tester" in w for w in res.get("warnings", []))


def test_docs_and_installer_setup_command_and_reply_contract() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    sh_text = (REPO_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")

    # Neither README code blocks nor install-server.sh may pass both stdin flags together.
    readme_code_blocks = "\n".join(re.findall(r"```[\s\S]*?```", readme))
    assert not re.search(r"--token-stdin\b[^\n]*--bridge-token-stdin\b", sh_text)
    assert not re.search(r"--token-stdin\s*\\?\s*\n\s*--bridge-token-stdin", readme_code_blocks)
    assert not re.search(r"--token-stdin\b[^\n]*--bridge-token-stdin\b", readme_code_blocks)
    assert "--token-file" in sh_text and "--bridge-token-file" in sh_text
    assert "--token-file" in readme and "--bridge-token-file" in readme

    # README onHostMessage example must match host.js contract (agent_reply / message).
    assert 'msg.type === "agent_reply"' in readme
    assert "msg.message" in readme
    assert 'msg.type === "reply"' not in readme

    # README security & operations docs stay aligned with remediation contracts.
    assert "LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS" in readme
    assert "LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS" in readme
    assert "single-tenant host" in readme
    assert "GET /api/v1/bridge/events/{event_id}" in readme
    assert "--env-file /etc/local-artifacts/server.env" in readme
    assert "/opt/local-artifacts/.venv/bin/local-artifacts-server" in readme
    assert "stateSchemaVersion" in readme
    assert "libraries: [...]" in readme
    assert "/proc" in readme


def test_install_server_sh_safety_and_syntax() -> None:
    sh_path = REPO_ROOT / "scripts" / "install-server.sh"
    raw = sh_path.read_bytes()
    assert b"\r\n" not in raw, "scripts/install-server.sh must use LF line endings"
    unit_tmpl = REPO_ROOT / "src" / "local_artifacts" / "resources" / "deploy" / "systemd" / "local-artifacts-server.service.in"
    assert b"\r\n" not in unit_tmpl.read_bytes(), "local-artifacts-server.service.in must use LF line endings"

    text = raw.decode("utf-8")
    assert "set -euo pipefail" in text
    assert "--install-dir" in text
    assert "--user" in text
    assert "--python" in text
    assert "--port" in text
    assert "--public-url" in text
    assert "--allowed-tailscale-users" in text
    assert "--configure-tailscale" in text
    assert "--tailscale-https-port" in text
    assert "--client-id" in text
    assert "--dry-run" in text
    assert "--uninstall" in text
    assert "bundle_vendor.py" in text and "--verify" in text
    assert "chmod 0640" in text
    assert 'chown "root:${SERVICE_GROUP}" "${ENV_FILE}"' in text
    assert "SERVICE_GROUP=\"$(id -gn \"${SERVICE_USER}\")\"" in text
    assert "umask 022" in text
    assert 'chown -R "root:${SERVICE_GROUP}" "${VENV_DIR}"' in text
    assert 'chmod -R g+rX,o-w "${VENV_DIR}"' in text
    assert 'chown -R "${SERVICE_USER}' not in text
    assert "LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS=" in text
    assert "per-client scoped agent token" in text
    assert "systemctl restart \"${UNIT_NAME}\"" in text
    assert "@PROTECT_HOME_DIRECTIVES@" in text
    assert "@SERVICE_GROUP@" in text
    assert "ProtectHome=tmpfs" in text
    assert "BindReadOnlyPaths={esc_spec(venv_norm)}" in text
    assert "import venv, ensurepip" in text
    assert "check_existing_env_drift" in text
    assert "|| echo '{}'" not in text
    assert 'data.get("TCP")' in text
    assert "validate_public_url" in text
    assert 'if auth_mode == "bearer_only" else ""' in text
    assert "tailscale serve status --json" in text
    assert "tailscale serve --bg" in text
    assert "Preserved user data" in text
    assert "su -s /bin/sh \"${SERVICE_USER}\" -c 'test -x \"$1\"' -- _ \"${VENV_DIR}/bin/local-artifacts-server\"" in text
    assert "env_path.write_text(" not in text
    assert "Path(out_path).write_text(" not in text
    assert text.count("def atomic_write_text(") == 1
    assert text.count("run_py_atomic ") == 3
    assert "tempfile.mkstemp(" in text
    assert "os.fsync(" in text
    assert "os.fchown(" in text
    assert "os.fchmod(" in text
    assert "os.replace(" in text
    # Must never execute `tailscale funnel` command.
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert not re.search(r"\btailscale\s+funnel\b", stripped), f"Unexpected funnel call: {line}"

    bash_exe = shutil.which("bash") or (
        r"C:\Program Files\Git\bin\bash.exe" if Path(r"C:\Program Files\Git\bin\bash.exe").is_file() else None
    )
    if bash_exe:
        proc = subprocess.run([bash_exe, "-n", str(sh_path)], check=False, capture_output=True, text=True)
        assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"


def test_install_server_sh_tailscale_tcp_and_fail_closed_checks(tmp_path: Path) -> None:
    sh_path = REPO_ROOT / "scripts" / "install-server.sh"
    bash_exe = shutil.which("bash") or (
        r"C:\Program Files\Git\bin\bash.exe" if Path(r"C:\Program Files\Git\bin\bash.exe").is_file() else None
    )
    if not bash_exe:
        pytest.skip("bash not available")

    def _to_bash_path(p: Path) -> str:
        s = p.as_posix()
        if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
            return f"/{s[0].lower()}{s[2:]}"
        return s

    def _run_with_stub(serve_stdout: str, serve_rc: int, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        bin_dir = tmp_path / "stub-bin"
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / "tailscale"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "status" && "$2" == "--json" ]]; then\n'
            '  cat <<\'JSON\'\n'
            '{"BackendState":"Running","Self":{"DNSName":"host.example.ts.net.","UserID":42},"User":{"42":{"LoginName":"alice@example.com"}}}\n'
            "JSON\n"
            "  exit 0\n"
            "fi\n"
            'if [[ "$1" == "serve" && "$2" == "status" && "$3" == "--json" ]]; then\n'
            f"  printf '%s\\n' {serve_stdout!r}\n"
            f"  exit {serve_rc}\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
            newline="\n",
        )
        stub.chmod(0o755)
        bin_posix = _to_bash_path(bin_dir)
        py_posix = _to_bash_path(Path(sys.executable))
        sh_posix = _to_bash_path(sh_path)
        env = {
            "PATH": f"{bin_posix}:/usr/bin:/bin",
            "MSYS_NO_PATHCONV": "1",
            "MSYS2_ARG_CONV_EXCL": "*",
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        }
        cmd = [bash_exe, sh_posix, "--dry-run", "--configure-tailscale", "--python", py_posix, *(extra_args or [])]
        return subprocess.run(cmd, check=False, capture_output=True, text=True, env=env)

    # Non-zero tailscale serve status must fail closed.
    bad_rc = _run_with_stub("{}", 1)
    assert bad_rc.returncode != 0
    assert "Failed to inspect tailscale serve status" in bad_rc.stderr

    # Invalid JSON must fail closed.
    bad_json = _run_with_stub("not-json", 0)
    assert bad_json.returncode != 0

    # Raw TCP listener on port 443 without matching Web handler must be refused.
    tcp_occ = _run_with_stub('{"TCP":{"443":{"TCPForward":"127.0.0.1:9000"}}}', 0)
    assert tcp_occ.returncode != 0
    assert "already occupied" in tcp_occ.stderr
    assert "TCP:443" in tcp_occ.stderr

    # Matching HTTPS Web handler on 443 succeeds and auto-detects login.
    ok_res = _run_with_stub(
        '{"TCP":{"443":{"HTTPS":true}},"Web":{"host.example.ts.net:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8195"}}}}}',
        0,
    )
    assert ok_res.returncode == 0, ok_res.stderr
    assert "alice@example.com" in ok_res.stdout


def test_install_server_sh_atomic_write_helper_behavior(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sh_text = (REPO_ROOT / "scripts" / "install-server.sh").read_text(encoding="utf-8")
    match = re.search(r"(def atomic_write_text\(.*?raise\n)", sh_text, re.DOTALL)
    assert match is not None, "atomic_write_text helper not found in scripts/install-server.sh"

    namespace: dict[str, object] = {
        "os": os,
        "tempfile": tempfile,
        "Path": Path,
    }
    exec(match.group(1), namespace)
    atomic_write_text = namespace["atomic_write_text"]
    assert callable(atomic_write_text)

    target = tmp_path / "server.env"
    atomic_write_text(target, "KEY=1\n", mode=0o640)
    assert target.read_text(encoding="utf-8") == "KEY=1\n"
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

    chown_calls: list[tuple[int, int, int]] = []
    chmod_calls: list[tuple[int, int]] = []
    fsync_calls: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (fsync_calls.append(fd), real_fsync(fd))[1])
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: chown_calls.append((fd, uid, gid)), raising=False)
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: chmod_calls.append((fd, mode)), raising=False)

    atomic_write_text(target, "KEY=2\n", mode=0o640)
    assert target.read_text(encoding="utf-8") == "KEY=2\n"
    assert len(fsync_calls) == 1
    assert len(chown_calls) == 1
    assert chmod_calls[-1][1] == 0o640
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

    def _boom(_src: object, _dst: object) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        atomic_write_text(target, "KEY=BROKEN\n", mode=0o640)
    assert target.read_text(encoding="utf-8") == "KEY=2\n"
    assert [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_env_example_documents_fail_closed_and_optional_keys() -> None:
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "empty = any tailnet user" not in env_example
    assert "fails closed when empty" in env_example
    assert "explicit '*'" in env_example
    assert "LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS=" in env_example
    assert "LOCAL_ARTIFACTS_FORWARDED_ALLOW_IPS=" in env_example
    for key, val in (
        ("LOCAL_ARTIFACTS_MAX_MEDIA_BYTES", DEFAULT_MAX_MEDIA_BYTES),
        ("LOCAL_ARTIFACTS_MAX_ARTIFACT_MEDIA_BYTES", DEFAULT_MAX_ARTIFACT_MEDIA_BYTES),
        ("LOCAL_ARTIFACTS_MAX_TOTAL_MEDIA_BYTES", DEFAULT_MAX_TOTAL_MEDIA_BYTES),
        ("LOCAL_ARTIFACTS_MAX_ARTIFACT_MEDIA_COUNT", DEFAULT_MAX_ARTIFACT_MEDIA_COUNT),
        ("LOCAL_ARTIFACTS_MEDIA_TOKEN_TTL_SEC", DEFAULT_MEDIA_TOKEN_TTL_SEC),
    ):
        assert f"# {key}={val}" in env_example


def test_skills_and_docs_media_workflow_contract() -> None:
    skills_root = REPO_ROOT / "src" / "local_artifacts" / "resources" / "skills"
    skill_files = [
        skills_root / "antigravity" / "local-artifacts" / "SKILL.md",
        skills_root / "codex" / "local-artifacts" / "SKILL.md",
        skills_root / "hermes" / "local-artifacts" / "SKILL.md",
        skills_root / "common" / "authoring-reference.md",
        REPO_ROOT / "README.md",
    ]
    shared_markers = (
        "media_paths",
        "upload_media",
        "list_media",
        "delete_media",
        "local-artifacts upload",
        "media-list",
        "media-delete",
        "--media <[alias=]path>",
        "media:<alias_or_basename>",
        "PNG",
        "WebP",
        "OGG",
        "SVG",
        "codec",
        "<video controls playsinline>",
        "data-no-lightbox",
        "data-lightbox-group",
        "openLightbox",
        "openArtifact",
        "optimize-media",
        "mediaUrl",
        "getMedia",
        "onMediaChanged",
        "404",
    )
    for path in skill_files:
        text = path.read_text(encoding="utf-8")
        for marker in shared_markers:
            assert marker in text, f"Missing {marker!r} in {path.relative_to(REPO_ROOT)}"

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "<data_dir>/media/" in readme
    assert "artifacts.db" in readme
    assert "one server process per SQLite DB + media directory" in readme
    assert "artifact.media_changed" in readme
    for key in (
        "LOCAL_ARTIFACTS_MAX_MEDIA_BYTES",
        "LOCAL_ARTIFACTS_MAX_ARTIFACT_MEDIA_BYTES",
        "LOCAL_ARTIFACTS_MAX_TOTAL_MEDIA_BYTES",
        "LOCAL_ARTIFACTS_MAX_ARTIFACT_MEDIA_COUNT",
        "LOCAL_ARTIFACTS_MEDIA_TOKEN_TTL_SEC",
    ):
        assert key in readme

    authoring_ref = (skills_root / "common" / "authoring-reference.md").read_text(encoding="utf-8")
    assert "{ type, src, alt?, caption?, poster? }" in authoring_ref
    assert "bare URL strings are ignored" in authoring_ref
    assert "Does **not** resolve `media:<alias>` placeholders" in authoring_ref
    assert "refreshMediaToken()" in authoring_ref
    assert 'role="button"' in authoring_ref
    assert "onclick" in authoring_ref
    assert 'tabindex="-1"' in authoring_ref
    assert "data-lightbox" in authoring_ref
    assert "Live-Appending Media Gallery + Feedback Pattern" in authoring_ref
    assert "Smart HTML Auto-Reload Guard" in authoring_ref
    assert "reconcile DOM nodes by `media_id`" in authoring_ref


def test_windows_wait_bridge_process_exit_helper_behavior() -> None:
    ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not ps_exe:
        pytest.skip("PowerShell not available")
    ps1 = REPO_ROOT / "src" / "local_artifacts" / "resources" / "deploy" / "windows" / "register-bridge-task.ps1"
    text = ps1.read_text(encoding="utf-8")
    match = re.search(r"(function Wait-BridgeProcessExit \{.*?\n\})", text, re.DOTALL)
    assert match is not None, "Wait-BridgeProcessExit helper not found"
    fn_code = match.group(1)

    ps_script = (
        "Set-StrictMode -Version Latest\n"
        "$ErrorActionPreference = 'Stop'\n"
        f"{fn_code}\n"
        "function Start-Sleep { param([int]$Milliseconds) }\n"
        "# 1. Matching config still alive -> returns $false\n"
        "function Get-CimInstance { param($ClassName, $Filter, $ErrorAction) "
        "[PSCustomObject]@{ CommandLine = 'pythonw.exe -m local_artifacts.bridge.main --config C:\\cfg\\a.toml' } }\n"
        "if (Wait-BridgeProcessExit -ConfigPath 'C:\\cfg\\a.toml' -MaxAttempts 2 -SleepMs 1) { throw 'Expected false for alive matching process' }\n"
        "# 2. Different config -> returns $true\n"
        "if (-not (Wait-BridgeProcessExit -ConfigPath 'C:\\cfg\\b.toml' -MaxAttempts 2 -SleepMs 1)) { throw 'Expected true for different config' }\n"
        "# 3. Restricted CIM error -> returns $true gracefully\n"
        "function Get-CimInstance { param($ClassName, $Filter, $ErrorAction) throw 'Access denied' }\n"
        "if (-not (Wait-BridgeProcessExit -ConfigPath '' -MaxAttempts 2 -SleepMs 1)) { throw 'Expected true on CIM error' }\n"
        "Write-Output 'OK'\n"
    )
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"Wait-BridgeProcessExit behavior failed:\n{proc.stdout}\n{proc.stderr}"
    assert "OK" in proc.stdout


def test_portability_lint_no_personal_leaks() -> None:
    # Build generic structural patterns without embedding literal personal strings.
    patterns = [
        ("tailnet-domain", re.compile(r"tail[a-z0-9]{6}\.ts\.net", re.IGNORECASE)),
        ("tailscale-ipv4", re.compile(r"\b100\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
        ("windows-user-path", re.compile("C:" + r"\\Users\\", re.IGNORECASE)),
        ("windows-user-path-fwd", re.compile("C:" + "/Users/", re.IGNORECASE)),
        ("attribution-trailer", re.compile("Co-Authored-" + "By", re.IGNORECASE)),
        ("generated-banner", re.compile("Generated " + "with", re.IGNORECASE)),
    ]

    skip_dirs = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", "dist", "build"}
    skip_files = {"THIRD_PARTY_NOTICES.md"}
    scan_exts = {".py", ".sh", ".ps1", ".md", ".yml", ".yaml", ".toml", ".in", ".js", ".css", ".html", ".example"}
    scan_names = {"Dockerfile", "LICENSE"}

    violations: list[str] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in skip_dirs for part in path.parts):
            continue
        if path.name in skip_files:
            continue
        if path.suffix.lower() not in scan_exts and path.name not in scan_names:
            continue
        # Skip huge minified vendor JS bundles
        if "vendor" in path.parts and path.suffix.lower() == ".js":
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = path.relative_to(REPO_ROOT)
        for label, regex in patterns:
            match = regex.search(content)
            if match:
                violations.append(f"{rel}: matched {label} ({match.group(0)!r})")

    assert not violations, "Portability lint violations found:\n" + "\n".join(violations)


def test_privacy_policy_packaged_and_linked() -> None:
    """Ensure PRIVACY.md exists, is included in sdist packaging, and is linked from README.md."""
    privacy_path = REPO_ROOT / "PRIVACY.md"
    assert privacy_path.is_file()
    privacy_text = privacy_path.read_text(encoding="utf-8")
    assert "agent harness" in privacy_text.lower()
    assert "?mt=" in privacy_text

    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"PRIVACY.md"' in pyproject_text

    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "[PRIVACY.md](PRIVACY.md)" in readme_text
