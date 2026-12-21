"""Tests for deployment templates, Docker config, deploy_manager, and repo portability."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from local_artifacts import deploy_manager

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
    assert "User=local-artifacts" in rendered
    assert 'ExecStart="/opt/local-artifacts/.venv/bin/local-artifacts-server"' in rendered
    assert not re.search(r"@[A-Z_]+@", rendered)


def test_render_systemd_bridge_unit() -> None:
    rendered = deploy_manager.render_systemd_bridge_unit(
        python_exec="/opt/venv/bin/python",
        config_path="/etc/xdg/local-artifacts/config.toml",
        work_dir="/var/tmp/local-artifacts",
    )
    assert 'ExecStart="/opt/venv/bin/python" -m local_artifacts.bridge.main' in rendered
    assert 'Environment="LOCAL_ARTIFACTS_CONFIG=/etc/xdg/local-artifacts/config.toml"' in rendered
    assert "Restart=always" in rendered
    assert not re.search(r"@[A-Z_]+@", rendered)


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
        '--config',
    ):
        assert expected in text, f"Missing {expected!r} in register-bridge-task.ps1"
    assert "SetEnvironmentVariable" not in text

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


def test_dockerfile_non_root_and_vendor_verify() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile
    assert ".[server]" in dockerfile
    assert "bundle_vendor.py --verify" in dockerfile
    assert "python:3.12-slim" in dockerfile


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


def test_install_server_sh_safety_and_syntax() -> None:
    sh_path = REPO_ROOT / "scripts" / "install-server.sh"
    text = sh_path.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert "--install-dir" in text
    assert "--user" in text
    assert "--port" in text
    assert "--public-url" in text
    assert "--configure-tailscale" in text
    assert "--tailscale-https-port" in text
    assert "--client-id" in text
    assert "--dry-run" in text
    assert "--uninstall" in text
    assert "bundle_vendor.py" in text and "--verify" in text
    assert "chmod 0600" in text
    assert "validate_public_url" in text
    assert 'if auth_mode == "bearer_only" else ""' in text
    assert "tailscale serve status --json" in text
    assert "tailscale serve --bg" in text
    assert "Preserved user data" in text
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
