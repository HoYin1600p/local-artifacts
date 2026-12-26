"""Unit tests for cross-platform harness MCP + skill installer and skill resources."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from importlib import resources
from pathlib import Path

import pytest

from local_artifacts.mcp_client.installer import (
    MANIFEST_FILENAME,
    detect_installed_harnesses,
    install_harnesses,
    resolve_harness_home,
)
from local_artifacts.mcp_client.yaml_patcher import (
    patch_hermes_hooks_yaml,
    patch_hermes_yaml,
    yaml_quote,
)


def _homes(tmp_path: Path) -> dict[str, Path]:
    return {
        "antigravity": tmp_path / "ag",
        "hermes": tmp_path / "hermes",
        "codex": tmp_path / "codex",
    }


def test_install_all_harnesses_preserves_existing_configs_and_creates_backups(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    fake_exe = tmp_path / "venv" / "local-artifacts-mcp.exe"

    ag_cfg = homes["antigravity"] / "mcp_config.json"
    ag_cfg.parent.mkdir(parents=True)
    ag_original = json.dumps({"mcpServers": {"other-tool": {"command": "other", "args": ["--x"]}}}, indent=2) + "\n"
    ag_cfg.write_text(ag_original, encoding="utf-8")

    hermes_cfg = homes["hermes"] / "config.yaml"
    hermes_cfg.parent.mkdir(parents=True)
    hermes_original = (
        "# Hermes user config\n"
        "model: default\n"
        "mcp_servers:\n"
        "  existing-srv:\n"
        '    command: "/usr/bin/existing"\n'
        '    args: ["--flag"]\n'
        "logging:\n"
        "  level: info\n"
    )
    hermes_cfg.write_text(hermes_original, encoding="utf-8")

    codex_cfg = homes["codex"] / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_original = '# top comment\nmodel = "o4-mini"\n\n[mcp_servers.other]\ncommand = "other"\nargs = []\n'
    codex_cfg.write_text(codex_original, encoding="utf-8")

    results = install_harnesses(
        ["antigravity", "hermes", "codex"],
        harness_homes=homes,
        mcp_command=fake_exe,
    )
    assert all(r["ok"] and r["changed"] and not r["skipped"] for r in results.values())
    assert "comments" in (results["codex"]["warning"] or "").lower()

    assert ag_cfg.with_name("mcp_config.json.bak").read_text(encoding="utf-8") == ag_original
    assert hermes_cfg.with_name("config.yaml.bak").read_text(encoding="utf-8") == hermes_original
    assert codex_cfg.with_name("config.toml.bak").read_text(encoding="utf-8") == codex_original

    ag_data = json.loads(ag_cfg.read_text(encoding="utf-8"))
    assert ag_data["mcpServers"]["other-tool"] == {"command": "other", "args": ["--x"]}
    assert ag_data["mcpServers"]["local-artifacts"] == {"command": str(fake_exe), "args": []}

    hermes_text = hermes_cfg.read_text(encoding="utf-8")
    assert "# Hermes user config" in hermes_text
    assert "existing-srv:" in hermes_text
    assert "logging:\n  level: info" in hermes_text
    assert f"command: {yaml_quote(str(fake_exe))}" in hermes_text

    codex_data = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert codex_data["model"] == "o4-mini"
    assert codex_data["mcp_servers"]["other"] == {"command": "other", "args": []}
    assert codex_data["mcp_servers"]["local-artifacts"] == {"command": str(fake_exe), "args": []}

    for name in ("antigravity", "hermes", "codex"):
        skill_dir = homes[name] / "skills" / "local-artifacts"
        assert (skill_dir / "SKILL.md").is_file()
        assert (skill_dir / "authoring-reference.md").is_file()
        manifest = json.loads((skill_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        assert set(manifest["files"].keys()) == {"SKILL.md", "authoring-reference.md"}

    second = install_harnesses(
        ["antigravity", "hermes", "codex"],
        harness_homes=homes,
        mcp_command=fake_exe,
    )
    assert all(r["ok"] and not r["changed"] and not r["skipped"] for r in second.values())


def test_hermes_yaml_empty_and_missing_sections(tmp_path: Path) -> None:
    h1 = tmp_path / "h1"
    install_harnesses(["hermes"], harness_homes={"hermes": h1}, mcp_command="/opt/venv/bin/local-artifacts-mcp")
    t1 = (h1 / "config.yaml").read_text(encoding="utf-8")
    assert "mcp_servers:" in t1
    assert "local-artifacts:" in t1

    h2 = tmp_path / "h2"
    h2.mkdir(parents=True)
    (h2 / "config.yaml").write_text("theme: dark\nmcp_servers: {}\n", encoding="utf-8")
    install_harnesses(["hermes"], harness_homes={"hermes": h2}, mcp_command="/opt/venv/bin/local-artifacts-mcp")
    t2 = (h2 / "config.yaml").read_text(encoding="utf-8")
    assert "theme: dark" in t2
    assert "mcp_servers: {}" not in t2
    assert "local-artifacts:" in t2


def test_hermes_yaml_sole_entry_uninstall_quoted_key_and_preserve_subkeys() -> None:
    # Sole entry uninstall emits `mcp_servers: {}` instead of bare `mcp_servers:`
    sole = (
        "model: default\n"
        "mcp_servers:\n"
        "  local-artifacts:\n"
        '    command: "/old/bin/local-artifacts-mcp"\n'
        "    args: []\n"
        "\n"
        "logging:\n"
        "  level: info\n"
    )
    removed, changed = patch_hermes_yaml(sole, "", uninstall=True)
    assert changed is True
    assert "mcp_servers: {}\n" in removed
    assert "local-artifacts" not in removed
    assert "logging:\n  level: info\n" in removed

    # Quoted `"mcp_servers":` key works on install, update, and uninstall
    quoted = 'theme: dark\n"mcp_servers": {}\n'
    installed, ch1 = patch_hermes_yaml(quoted, "/opt/bin/la-mcp", uninstall=False)
    assert ch1 is True
    assert '"mcp_servers":\n' in installed
    assert "local-artifacts:" in installed

    uninstalled, ch2 = patch_hermes_yaml(installed, "", uninstall=True)
    assert ch2 is True
    assert '"mcp_servers": {}\n' in uninstalled

    # Unknown user subkeys (`env:`, `timeout:`) are preserved on command update
    with_extras = (
        "mcp_servers:\n"
        "  local-artifacts:\n"
        '    command: "/old/bin/local-artifacts-mcp"\n'
        "    args: []\n"
        "    timeout: 45\n"
        "    env:\n"
        '      LOCAL_ARTIFACTS_URL: "https://example.ts.net"\n'
        "      CUSTOM_FLAG: '1'\n"
    )
    updated, ch3 = patch_hermes_yaml(with_extras, "/new/bin/local-artifacts-mcp", uninstall=False)
    assert ch3 is True
    assert 'command: "/new/bin/local-artifacts-mcp"' in updated
    assert "timeout: 45" in updated
    assert "env:\n" in updated
    assert 'LOCAL_ARTIFACTS_URL: "https://example.ts.net"' in updated
    assert "CUSTOM_FLAG: '1'" in updated

    # Idempotent re-run
    updated_again, ch4 = patch_hermes_yaml(updated, "/new/bin/local-artifacts-mcp", uninstall=False)
    assert ch4 is False
    assert updated_again == updated


def test_yaml_quote_escapes_yaml11_line_breaks() -> None:
    quoted = yaml_quote("a\u0085b\u2028c\u2029d")
    assert "\\u0085" in quoted
    assert "\\u2028" in quoted
    assert "\\u2029" in quoted
    assert quoted.isascii()


def test_dry_run_does_not_touch_disk(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    results = install_harnesses(
        ["antigravity", "hermes", "codex"],
        dry_run=True,
        harness_homes=homes,
        mcp_command="/opt/bin/local-artifacts-mcp",
    )
    assert all(r["ok"] and r["dry_run"] and r["changed"] for r in results.values())
    for home in homes.values():
        assert not home.exists()


def test_refuses_overwrite_of_user_modified_skill_without_force(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    exe = "/opt/bin/local-artifacts-mcp"
    install_harnesses(["antigravity"], harness_homes=homes, mcp_command=exe)

    skill_md = homes["antigravity"] / "skills" / "local-artifacts" / "SKILL.md"
    custom_text = skill_md.read_text(encoding="utf-8") + "\n# User customization\n"
    skill_md.write_text(custom_text, encoding="utf-8")

    res = install_harnesses(["antigravity"], harness_homes=homes, mcp_command=exe)
    assert res["antigravity"]["skipped"] is True
    assert res["antigravity"]["ok"] is False
    assert "--force" in res["antigravity"]["warning"]
    assert skill_md.read_text(encoding="utf-8") == custom_text

    res_force = install_harnesses(["antigravity"], harness_homes=homes, mcp_command=exe, force=True)
    assert res_force["antigravity"]["ok"] is True
    assert res_force["antigravity"]["skipped"] is False
    assert "# User customization" not in skill_md.read_text(encoding="utf-8")


def test_uninstall_removes_only_local_artifacts_and_preserves_untracked_files(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    exe = "/opt/bin/local-artifacts-mcp"

    (homes["antigravity"]).mkdir(parents=True)
    (homes["antigravity"] / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"keep-me": {"command": "keep", "args": []}}}), encoding="utf-8"
    )
    (homes["hermes"]).mkdir(parents=True)
    (homes["hermes"] / "config.yaml").write_text(
        'mcp_servers:\n  keep-me:\n    command: "keep"\n    args: []\n', encoding="utf-8"
    )
    (homes["codex"]).mkdir(parents=True)
    (homes["codex"] / "config.toml").write_text(
        '[mcp_servers.keep-me]\ncommand = "keep"\nargs = []\n', encoding="utf-8"
    )

    install_harnesses(["antigravity", "hermes", "codex"], harness_homes=homes, mcp_command=exe)

    # Add an untracked user file inside Codex skill dir
    untracked = homes["codex"] / "skills" / "local-artifacts" / "user-notes.md"
    untracked.write_text("# My personal notes\n", encoding="utf-8")

    unres = install_harnesses(["antigravity", "hermes", "codex"], harness_homes=homes, uninstall=True)
    assert all(r["ok"] and r["changed"] for r in unres.values())

    ag = json.loads((homes["antigravity"] / "mcp_config.json").read_text(encoding="utf-8"))
    assert "local-artifacts" not in ag["mcpServers"]
    assert "keep-me" in ag["mcpServers"]

    hm = (homes["hermes"] / "config.yaml").read_text(encoding="utf-8")
    assert "local-artifacts" not in hm
    assert "keep-me:" in hm

    cx = tomllib.loads((homes["codex"] / "config.toml").read_text(encoding="utf-8"))
    assert "local-artifacts" not in cx["mcp_servers"]
    assert "keep-me" in cx["mcp_servers"]

    # Empty skill dirs removed; Codex dir kept with user-notes.md intact
    assert not (homes["antigravity"] / "skills" / "local-artifacts").exists()
    assert not (homes["hermes"] / "skills" / "local-artifacts").exists()
    codex_skill_dir = homes["codex"] / "skills" / "local-artifacts"
    assert codex_skill_dir.is_dir()
    assert untracked.read_text(encoding="utf-8") == "# My personal notes\n"
    assert not (codex_skill_dir / "SKILL.md").exists()
    assert not (codex_skill_dir / MANIFEST_FILENAME).exists()
    assert "user-notes.md" in (unres["codex"]["warning"] or "")


def test_detect_installed_harnesses(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    homes["codex"].mkdir(parents=True)
    detected = detect_installed_harnesses(overrides=homes)
    assert detected == ["codex"]


def test_codex_symlink_target_preserved(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    homes["codex"].mkdir(parents=True)
    target = tmp_path / "dotfiles" / "codex.toml"
    target.parent.mkdir(parents=True)
    target.write_text('model = "o4-mini"\n', encoding="utf-8")
    link_path = homes["codex"] / "config.toml"
    try:
        link_path.symlink_to(target)
    except OSError:
        # Windows without Developer Mode / symlink privilege
        return

    res = install_harnesses(["codex"], harness_homes=homes, mcp_command="/opt/bin/local-artifacts-mcp")
    assert res["codex"]["ok"] is True
    assert link_path.is_symlink()
    assert "symlink" in (res["codex"]["warning"] or "").lower()
    data = tomllib.loads(target.read_text(encoding="utf-8"))
    assert data["mcp_servers"]["local-artifacts"]["command"] == "/opt/bin/local-artifacts-mcp"


def test_resolve_harness_home_env_overrides(tmp_path: Path) -> None:
    env = {
        "ANTIGRAVITY_HOME": str(tmp_path / "custom-ag"),
        "HERMES_HOME": str(tmp_path / "custom-hermes"),
        "CODEX_HOME": str(tmp_path / "custom-codex"),
    }
    assert resolve_harness_home("antigravity", env=env) == tmp_path / "custom-ag"
    assert resolve_harness_home("hermes", env=env) == tmp_path / "custom-hermes"
    assert resolve_harness_home("codex", env=env) == tmp_path / "custom-codex"


def test_packaged_skills_are_portable_and_complete() -> None:
    base = resources.files("local_artifacts.resources.skills")
    ref = base.joinpath("common", "authoring-reference.md").read_text(encoding="utf-8")
    for fn in (
        "getState",
        "saveState",
        "submit",
        "notify",
        "setDirty",
        "onHostMessage",
        "onStateChanged",
        "onBeforeReload",
        "openArtifact",
        "optimize-media",
        "ready",
        "getMeta",
    ):
        assert fn in ref
    for lib in ("chartjs", "marked", "mermaid", "lucide"):
        assert lib in ref
    assert "100dvh" in ref
    assert "16px" in ref
    assert "viewport-fit=cover" in ref
    assert "--la-accent-text" in ref
    assert "artifactVersion" in ref
    assert "timestamp" in ref

    docs = [ref]
    for harness in ("antigravity", "hermes", "codex"):
        text = base.joinpath(harness, "local-artifacts", "SKILL.md").read_text(encoding="utf-8")
        assert "<artifact_event>" in text
        assert "reply_to_artifact" in text
        assert "update_artifact" in text
        assert "ack_event_id" in text
        if harness == "hermes":
            assert "local-artifacts publish" in text
            assert "${HERMES_SESSION_ID}" in text
        docs.append(text)

    combined = "\n".join(docs)
    assert not re.search(r"tail[a-z0-9]{6}\.ts\.net", combined)
    assert not re.search(r"\b100\.\d+\.\d+\.\d+\b", combined)
    assert ("Co-Authored-" + "By") not in combined
    assert ("Generated " + "with") not in combined
    assert "--la-fg" not in ref
    assert "--la-input-bg" not in ref
    assert "--la-text" in ref
    assert "--la-surface-2" in ref
    assert '"agent_reply"' in ref


def test_uninstall_preserves_yaml_sibling_comment_and_guards_modified_skills(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    exe = "/opt/bin/local-artifacts-mcp"

    hermes_cfg = homes["hermes"] / "config.yaml"
    hermes_cfg.parent.mkdir(parents=True)
    hermes_cfg.write_text(
        (
            "mcp_servers:\n"
            f'  local-artifacts:\n    command: "{exe}"\n    args: []\n'
            "  # Sibling server comment must stay\n"
            "  keep-me:\n"
            '    command: "keep"\n'
            "    args: []\n"
        ),
        encoding="utf-8",
    )

    install_harnesses(["hermes"], harness_homes=homes, mcp_command=exe)
    skill_md = homes["hermes"] / "skills" / "local-artifacts" / "SKILL.md"
    custom_text = skill_md.read_text(encoding="utf-8") + "\n# User edit\n"
    skill_md.write_text(custom_text, encoding="utf-8")

    res = install_harnesses(["hermes"], harness_homes=homes, uninstall=True, force=False)
    assert res["hermes"]["skipped"] is True
    assert res["hermes"]["ok"] is False
    assert "--force" in res["hermes"]["warning"]
    assert skill_md.read_text(encoding="utf-8") == custom_text

    hm_text = hermes_cfg.read_text(encoding="utf-8")
    assert "local-artifacts:" not in hm_text
    assert "  # Sibling server comment must stay\n" in hm_text
    assert "  keep-me:\n" in hm_text

    res_force = install_harnesses(["hermes"], harness_homes=homes, uninstall=True, force=True)
    assert res_force["hermes"]["ok"] is True
    assert not (homes["hermes"] / "skills" / "local-artifacts").exists()


def test_install_and_uninstall_hooks_and_antigravity_cli_permissions(tmp_path: Path) -> None:
    fake_gemini = tmp_path / ".gemini"
    ag_home = fake_gemini / "config"
    ag_cli_home = fake_gemini / "antigravity-cli"
    hermes_home = tmp_path / "hermes"
    codex_home = tmp_path / "codex"
    for d in (ag_home, ag_cli_home, hermes_home, codex_home):
        d.mkdir(parents=True)

    # Seed existing configs with unrelated entries
    ag_cli_settings = ag_cli_home / "settings.json"
    ag_cli_settings.write_text(
        json.dumps({"permissions": {"allow": ["mcp(other/*)"]}}, indent=2) + "\n",
        encoding="utf-8",
    )
    codex_hooks = codex_home / "hooks.json"
    codex_hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [{"hooks": [{"type": "command", "command": "keep-stop.py", "timeout": 5}]}],
                    "UserPromptSubmit": [
                        {"hooks": [{"type": "command", "command": "keep-ups.py", "timeout": 5}]}
                    ],
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    hermes_cfg = hermes_home / "config.yaml"
    hermes_cfg.write_text(
        (
            "# Keep this comment\n"
            "hooks:\n"
            "  post_tool_call:\n"
            '    - command: "keep-post.py"\n'
            "      timeout: 10\n"
            "  pre_llm_call:\n"
            '    - command: "keep-pre.py"\n'
            "      timeout: 5\n"
        ),
        encoding="utf-8",
    )

    homes = {"antigravity": ag_home, "hermes": hermes_home, "codex": codex_home}
    res = install_harnesses(
        ["antigravity", "hermes", "codex"],
        harness_homes=homes,
        mcp_command="/opt/venv/bin/local-artifacts-mcp",
        hook_command="/opt/venv/bin/local-artifacts-hook",
    )
    assert all(r["ok"] and r["changed"] for r in res.values())

    # Antigravity hooks.json + sibling antigravity-cli/settings.json
    ag_h = json.loads((ag_home / "hooks.json").read_text(encoding="utf-8"))
    assert ag_h["local-artifacts"]["PreInvocation"][0]["command"] == "/opt/venv/bin/local-artifacts-hook antigravity"
    ag_p = json.loads(ag_cli_settings.read_text(encoding="utf-8"))
    assert ag_p["permissions"]["allow"] == ["mcp(other/*)", "mcp(local-artifacts/*)"]

    # Codex hooks.json preserves Stop + existing UserPromptSubmit
    cx_h = json.loads(codex_hooks.read_text(encoding="utf-8"))
    assert cx_h["hooks"]["Stop"][0]["hooks"][0]["command"] == "keep-stop.py"
    assert cx_h["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] == "keep-ups.py"
    assert (
        cx_h["hooks"]["UserPromptSubmit"][1]["hooks"][0]["command"]
        == "/opt/venv/bin/local-artifacts-hook codex"
    )

    # Hermes config.yaml preserves comment, post_tool_call, and sibling pre_llm_call
    hm_t = hermes_cfg.read_text(encoding="utf-8")
    assert "# Keep this comment" in hm_t
    assert "keep-post.py" in hm_t
    assert "keep-pre.py" in hm_t
    assert 'command: "/opt/venv/bin/local-artifacts-hook hermes"' in hm_t

    # Idempotent re-run reports changed=False across all 3 harnesses
    res2 = install_harnesses(
        ["antigravity", "hermes", "codex"],
        harness_homes=homes,
        mcp_command="/opt/venv/bin/local-artifacts-mcp",
        hook_command="/opt/venv/bin/local-artifacts-hook",
    )
    assert all(r["ok"] and not r["changed"] for r in res2.values())

    # Uninstall removes ONLY managed hooks and permissions
    unres = install_harnesses(["antigravity", "hermes", "codex"], harness_homes=homes, uninstall=True)
    assert all(r["ok"] and r["changed"] for r in unres.values())
    assert "local-artifacts" not in json.loads((ag_home / "hooks.json").read_text(encoding="utf-8"))
    assert json.loads(ag_cli_settings.read_text(encoding="utf-8"))["permissions"]["allow"] == ["mcp(other/*)"]
    cx_after = json.loads(codex_hooks.read_text(encoding="utf-8"))
    assert cx_after["hooks"]["Stop"][0]["hooks"][0]["command"] == "keep-stop.py"
    assert len(cx_after["hooks"]["UserPromptSubmit"]) == 1
    assert cx_after["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] == "keep-ups.py"
    hm_after = hermes_cfg.read_text(encoding="utf-8")
    assert "local-artifacts-hook" not in hm_after
    assert "keep-post.py" in hm_after
    assert "keep-pre.py" in hm_after


def test_hermes_hooks_pyyaml_indentless_list_and_sibling_comments() -> None:
    initial = (
        "hooks:\n"
        "  pre_llm_call:\n"
        '  - command: "keep.py"\n'
        "    timeout: 5\n"
        "  # Keep sibling event comment\n"
        "  post_tool_call:\n"
        '  - command: "keep-post.py"\n'
        "    timeout: 10\n"
    )
    installed, changed = patch_hermes_hooks_yaml(
        initial,
        "/opt/venv/bin/local-artifacts-hook hermes",
        timeout=5,
    )
    assert changed is True
    assert '  - command: "/opt/venv/bin/local-artifacts-hook hermes"\n    timeout: 5\n' in installed
    assert '  - command: "keep.py"\n    timeout: 5\n' in installed
    assert "  # Keep sibling event comment\n" in installed
    assert "  post_tool_call:\n" in installed

    again, changed_again = patch_hermes_hooks_yaml(
        installed,
        "/opt/venv/bin/local-artifacts-hook hermes",
        timeout=5,
    )
    assert changed_again is False
    assert again == installed

    uninstalled, changed_rm = patch_hermes_hooks_yaml(installed, "", uninstall=True)
    assert changed_rm is True
    assert uninstalled == initial

    # Removing the sole event item keeps comments preceding the next sibling event
    sole_event = (
        "hooks:\n"
        "  pre_llm_call:\n"
        '  - command: "/opt/venv/bin/local-artifacts-hook hermes"\n'
        "    timeout: 5\n"
        "  # Keep comment before post_tool_call\n"
        "  post_tool_call:\n"
        '  - command: "keep-post.py"\n'
        "    timeout: 10\n"
    )
    removed_ev, changed_ev = patch_hermes_hooks_yaml(sole_event, "", uninstall=True)
    assert changed_ev is True
    assert "pre_llm_call:" not in removed_ev
    assert "  # Keep comment before post_tool_call\n" in removed_ev
    assert "  post_tool_call:\n" in removed_ev


def test_hermes_hooks_reordered_keys_update_without_duplicating_command() -> None:
    reordered = (
        "hooks:\n"
        "  pre_llm_call:\n"
        "    - timeout: 9\n"
        '      command: "/old/bin/local-artifacts-hook hermes"\n'
    )
    updated, changed = patch_hermes_hooks_yaml(
        reordered,
        "/new/bin/local-artifacts-hook hermes",
        timeout=5,
    )
    assert changed is True
    assert updated.count("command:") == 1
    assert updated.count("timeout:") == 1
    assert "    - timeout: 5\n" in updated
    assert '      command: "/new/bin/local-artifacts-hook hermes"\n' in updated

    again, changed_again = patch_hermes_hooks_yaml(
        updated,
        "/new/bin/local-artifacts-hook hermes",
        timeout=5,
    )
    assert changed_again is False
    assert again == updated


def test_codex_custom_hook_command_override_updates_and_uninstalls(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir(parents=True)
    codex_hooks = codex_home / "hooks.json"
    codex_hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {"hooks": [{"type": "command", "command": "keep-ups.py", "timeout": 5}]},
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/custom/bin/my-wrapper codex",
                                    "timeout": 5,
                                    "statusMessage": "Checking local-artifacts inbox",
                                }
                            ]
                        },
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    homes = {"codex": codex_home}
    res = install_harnesses(
        ["codex"],
        harness_homes=homes,
        mcp_command="/opt/venv/bin/local-artifacts-mcp",
        hook_command="/custom/bin/my-wrapper-v2",
    )
    assert res["codex"]["ok"] is True
    assert res["codex"]["changed"] is True

    after_install = json.loads(codex_hooks.read_text(encoding="utf-8"))
    ups = after_install["hooks"]["UserPromptSubmit"]
    assert len(ups) == 2
    assert ups[0]["hooks"][0]["command"] == "keep-ups.py"
    assert ups[1]["hooks"][0]["command"] == "/custom/bin/my-wrapper-v2 codex"
    assert ups[1]["hooks"][0]["statusMessage"] == "Checking local-artifacts inbox"

    res_again = install_harnesses(
        ["codex"],
        harness_homes=homes,
        mcp_command="/opt/venv/bin/local-artifacts-mcp",
        hook_command="/custom/bin/my-wrapper-v2",
    )
    assert res_again["codex"]["ok"] is True
    assert res_again["codex"]["changed"] is False

    unres = install_harnesses(["codex"], harness_homes=homes, uninstall=True)
    assert unres["codex"]["ok"] is True
    assert unres["codex"]["changed"] is True
    after_uninstall = json.loads(codex_hooks.read_text(encoding="utf-8"))
    ups_after = after_uninstall["hooks"]["UserPromptSubmit"]
    assert len(ups_after) == 1
    assert ups_after[0]["hooks"][0]["command"] == "keep-ups.py"


def test_hermes_hooks_preserves_nested_env_keys_and_rejects_block_scalar() -> None:
    nested = (
        "hooks:\n"
        "  pre_llm_call:\n"
        '    - command: "/old/bin/local-artifacts-hook hermes"\n'
        "      timeout: 10\n"
        "      env:\n"
        "        timeout: 3\n"
        '        command: "nested-keep"\n'
    )
    updated, changed = patch_hermes_hooks_yaml(
        nested,
        "/new/bin/local-artifacts-hook hermes",
        timeout=5,
    )
    assert changed is True
    assert '    - command: "/new/bin/local-artifacts-hook hermes"\n' in updated
    assert "      timeout: 5\n" in updated
    assert "        timeout: 3\n" in updated
    assert '        command: "nested-keep"\n' in updated

    block_scalar = (
        "hooks:\n"
        "  pre_llm_call:\n"
        "    - command: >-\n"
        "        /old/bin/local-artifacts-hook hermes\n"
        "      timeout: 10\n"
    )
    with pytest.raises(ValueError, match="block-scalar"):
        patch_hermes_hooks_yaml(block_scalar, "/new/bin/local-artifacts-hook hermes", timeout=5)


def test_uninstall_refuses_to_delete_edited_obsolete_manifest_entry_without_force(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    exe = "/opt/bin/local-artifacts-mcp"
    install_harnesses(["codex"], harness_homes=homes, mcp_command=exe)

    skill_dir = homes["codex"] / "skills" / "local-artifacts"
    obsolete = skill_dir / "legacy-ref.md"
    obsolete.write_text("# Old packaged content\n", encoding="utf-8")

    manifest_path = skill_dir / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["legacy-ref.md"] = hashlib.sha256(b"# Old packaged content\n").hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    # User edits the obsolete manifest-tracked file
    obsolete.write_text("# User customized obsolete file\n", encoding="utf-8")

    res = install_harnesses(["codex"], harness_homes=homes, uninstall=True, force=False)
    assert res["codex"]["skipped"] is True
    assert res["codex"]["ok"] is False
    assert "legacy-ref.md" in (res["codex"]["warning"] or "")
    assert obsolete.read_text(encoding="utf-8") == "# User customized obsolete file\n"

    # With force=True, obsolete tracked file is removed
    res_force = install_harnesses(["codex"], harness_homes=homes, uninstall=True, force=True)
    assert res_force["codex"]["ok"] is True
    assert not obsolete.exists()
    assert not skill_dir.exists()


def test_uninstall_malformed_manifest_and_empty_json_vs_toml_removal(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    exe = "/opt/bin/local-artifacts-mcp"
    install_harnesses(["antigravity", "codex"], harness_homes=homes, mcp_command=exe)

    # Corrupt Antigravity manifest -> uninstall skips without --force
    ag_skill_dir = homes["antigravity"] / "skills" / "local-artifacts"
    (ag_skill_dir / MANIFEST_FILENAME).write_text("{not valid json", encoding="utf-8")
    res_bad = install_harnesses(["antigravity"], harness_homes=homes, uninstall=True, force=False)
    assert res_bad["antigravity"]["skipped"] is True
    assert res_bad["antigravity"]["ok"] is False
    assert (ag_skill_dir / "SKILL.md").is_file()

    # Dry-run uninstall does not remove files on disk
    res_dry = install_harnesses(["codex"], harness_homes=homes, uninstall=True, dry_run=True)
    assert res_dry["codex"]["ok"] is True
    assert res_dry["codex"]["dry_run"] is True
    assert (homes["codex"] / "skills" / "local-artifacts" / "SKILL.md").is_file()
    assert "local-artifacts" in (homes["codex"] / "config.toml").read_text(encoding="utf-8")

    # Force uninstall on sole-entry JSON keeps empty mcpServers dict; TOML becomes empty
    res_done = install_harnesses(["antigravity", "codex"], harness_homes=homes, uninstall=True, force=True)
    assert all(r["ok"] and not r["skipped"] for r in res_done.values())
    assert res_done["codex"]["changed"] is True
    assert res_done["antigravity"]["changed"] is False
    ag_after = json.loads((homes["antigravity"] / "mcp_config.json").read_text(encoding="utf-8"))
    assert ag_after == {"mcpServers": {}}
    assert (homes["codex"] / "config.toml").read_text(encoding="utf-8") == ""


def test_uninstall_symlink_preserved_and_unmodified_obsolete_removed(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    homes["antigravity"].mkdir(parents=True)
    target = tmp_path / "dotfiles" / "mcp_config.json"
    target.parent.mkdir(parents=True)
    target.write_text('{"mcpServers": {}}\n', encoding="utf-8")
    link = homes["antigravity"] / "mcp_config.json"
    try:
        link.symlink_to(target)
    except OSError:
        return

    exe = "/opt/bin/local-artifacts-mcp"
    install_harnesses(["antigravity"], harness_homes=homes, mcp_command=exe)
    skill_dir = homes["antigravity"] / "skills" / "local-artifacts"
    obsolete = skill_dir / "old-doc.md"
    obsolete_bytes = b"# Unmodified old doc\n"
    obsolete.write_bytes(obsolete_bytes)
    manifest_path = skill_dir / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["old-doc.md"] = hashlib.sha256(obsolete_bytes).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    res = install_harnesses(["antigravity"], harness_homes=homes, uninstall=True, force=False)
    assert res["antigravity"]["ok"] is True
    assert link.is_symlink()
    assert not obsolete.exists()
    assert not skill_dir.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == {"mcpServers": {}}
