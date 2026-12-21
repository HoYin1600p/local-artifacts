"""Unit tests for cross-platform harness MCP + skill installer and skill resources."""

from __future__ import annotations

import json
import re
import tomllib
from importlib import resources
from pathlib import Path

from local_artifacts.mcp_client.installer import (
    MANIFEST_FILENAME,
    install_harnesses,
    resolve_harness_home,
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

    # Pre-populate unrelated entries in all 3 harness configs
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
        "    command: \"/usr/bin/existing\"\n"
        "    args: [\"--flag\"]\n"
        "logging:\n"
        "  level: info\n"
    )
    hermes_cfg.write_text(hermes_original, encoding="utf-8")

    codex_cfg = homes["codex"] / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_original = 'model = "o4-mini"\n\n[mcp_servers.other]\ncommand = "other"\nargs = []\n'
    codex_cfg.write_text(codex_original, encoding="utf-8")

    results = install_harnesses(
        ["antigravity", "hermes", "codex"],
        harness_homes=homes,
        mcp_command=fake_exe,
    )
    assert all(r["ok"] and r["changed"] and not r["skipped"] for r in results.values())

    # Backups match original contents byte-for-byte
    assert ag_cfg.with_name("mcp_config.json.bak").read_text(encoding="utf-8") == ag_original
    assert hermes_cfg.with_name("config.yaml.bak").read_text(encoding="utf-8") == hermes_original
    assert codex_cfg.with_name("config.toml.bak").read_text(encoding="utf-8") == codex_original

    # Antigravity preserved sibling
    ag_data = json.loads(ag_cfg.read_text(encoding="utf-8"))
    assert ag_data["mcpServers"]["other-tool"] == {"command": "other", "args": ["--x"]}
    assert ag_data["mcpServers"]["local-artifacts"] == {"command": str(fake_exe), "args": []}

    # Hermes preserved comment, unrelated keys, sibling MCP server, and quoted Windows path
    hermes_text = hermes_cfg.read_text(encoding="utf-8")
    assert "# Hermes user config" in hermes_text
    assert "existing-srv:" in hermes_text
    assert "logging:\n  level: info" in hermes_text
    assert f"command: {json.dumps(str(fake_exe))}" in hermes_text

    # Codex preserved top-level key and sibling MCP table
    codex_data = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert codex_data["model"] == "o4-mini"
    assert codex_data["mcp_servers"]["other"] == {"command": "other", "args": []}
    assert codex_data["mcp_servers"]["local-artifacts"] == {"command": str(fake_exe), "args": []}

    # Skill files + manifest installed for all harnesses
    for name in ("antigravity", "hermes", "codex"):
        skill_dir = homes[name] / "skills" / "local-artifacts"
        assert (skill_dir / "SKILL.md").is_file()
        assert (skill_dir / "authoring-reference.md").is_file()
        manifest = json.loads((skill_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        assert set(manifest["files"].keys()) == {"SKILL.md", "authoring-reference.md"}

    # Idempotent second run: zero changes
    second = install_harnesses(
        ["antigravity", "hermes", "codex"],
        harness_homes=homes,
        mcp_command=fake_exe,
    )
    assert all(r["ok"] and not r["changed"] and not r["skipped"] for r in second.values())


def test_hermes_yaml_empty_and_missing_sections(tmp_path: Path) -> None:
    # Missing file
    h1 = tmp_path / "h1"
    install_harnesses(["hermes"], harness_homes={"hermes": h1}, mcp_command="/opt/venv/bin/local-artifacts-mcp")
    t1 = (h1 / "config.yaml").read_text(encoding="utf-8")
    assert "mcp_servers:" in t1
    assert "local-artifacts:" in t1

    # Inline empty mapping
    h2 = tmp_path / "h2"
    h2.mkdir(parents=True)
    (h2 / "config.yaml").write_text("theme: dark\nmcp_servers: {}\n", encoding="utf-8")
    install_harnesses(["hermes"], harness_homes={"hermes": h2}, mcp_command="/opt/venv/bin/local-artifacts-mcp")
    t2 = (h2 / "config.yaml").read_text(encoding="utf-8")
    assert "theme: dark" in t2
    assert "mcp_servers: {}" not in t2
    assert "local-artifacts:" in t2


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

    # Without force -> refused and user edit preserved
    res = install_harnesses(["antigravity"], harness_homes=homes, mcp_command=exe)
    assert res["antigravity"]["skipped"] is True
    assert res["antigravity"]["ok"] is False
    assert "--force" in res["antigravity"]["warning"]
    assert skill_md.read_text(encoding="utf-8") == custom_text

    # With force -> overwritten cleanly
    res_force = install_harnesses(["antigravity"], harness_homes=homes, mcp_command=exe, force=True)
    assert res_force["antigravity"]["ok"] is True
    assert res_force["antigravity"]["skipped"] is False
    assert "# User customization" not in skill_md.read_text(encoding="utf-8")


def test_uninstall_removes_only_local_artifacts(tmp_path: Path) -> None:
    homes = _homes(tmp_path)
    exe = "/opt/bin/local-artifacts-mcp"

    # Seed siblings
    (homes["antigravity"]).mkdir(parents=True)
    (homes["antigravity"] / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"keep-me": {"command": "keep", "args": []}}}), encoding="utf-8"
    )
    (homes["hermes"]).mkdir(parents=True)
    (homes["hermes"] / "config.yaml").write_text(
        "mcp_servers:\n  keep-me:\n    command: \"keep\"\n    args: []\n", encoding="utf-8"
    )
    (homes["codex"]).mkdir(parents=True)
    (homes["codex"] / "config.toml").write_text(
        '[mcp_servers.keep-me]\ncommand = "keep"\nargs = []\n', encoding="utf-8"
    )

    install_harnesses(["antigravity", "hermes", "codex"], harness_homes=homes, mcp_command=exe)
    unres = install_harnesses(["antigravity", "hermes", "codex"], harness_homes=homes, uninstall=True)
    assert all(r["ok"] and r["changed"] for r in unres.values())

    # Siblings preserved; local-artifacts removed; skill dirs deleted
    ag = json.loads((homes["antigravity"] / "mcp_config.json").read_text(encoding="utf-8"))
    assert "local-artifacts" not in ag["mcpServers"]
    assert "keep-me" in ag["mcpServers"]

    hm = (homes["hermes"] / "config.yaml").read_text(encoding="utf-8")
    assert "local-artifacts" not in hm
    assert "keep-me:" in hm

    cx = tomllib.loads((homes["codex"] / "config.toml").read_text(encoding="utf-8"))
    assert "local-artifacts" not in cx["mcp_servers"]
    assert "keep-me" in cx["mcp_servers"]

    for name in ("antigravity", "hermes", "codex"):
        assert not (homes[name] / "skills" / "local-artifacts").exists()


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
        "ready",
        "getMeta",
    ):
        assert fn in ref
    for lib in ("chartjs", "marked", "mermaid", "lucide"):
        assert lib in ref
    assert "100dvh" in ref
    assert "16px" in ref

    docs = [ref]
    for harness in ("antigravity", "hermes", "codex"):
        text = base.joinpath(harness, "local-artifacts", "SKILL.md").read_text(encoding="utf-8")
        assert "<artifact_event>" in text
        assert "reply_to_artifact" in text
        assert "update_artifact" in text
        assert "ack_event_id" in text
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

    # Without --force, uninstall refuses to delete the modified skill dir
    res = install_harnesses(["hermes"], harness_homes=homes, uninstall=True, force=False)
    assert res["hermes"]["skipped"] is True
    assert res["hermes"]["ok"] is False
    assert "--force" in res["hermes"]["warning"]
    assert skill_md.read_text(encoding="utf-8") == custom_text

    # Sibling comment above keep-me was preserved verbatim
    hm_text = hermes_cfg.read_text(encoding="utf-8")
    assert "local-artifacts:" not in hm_text
    assert "  # Sibling server comment must stay\n" in hm_text
    assert "  keep-me:\n" in hm_text

    # With --force, modified skill dir is removed
    res_force = install_harnesses(["hermes"], harness_homes=homes, uninstall=True, force=True)
    assert res_force["hermes"]["ok"] is True
    assert not (homes["hermes"] / "skills" / "local-artifacts").exists()
