"""CLI subcommand handlers for built-in ``local-artifacts`` templates."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from local_artifacts.mcp_client.client_base import parse_media_spec
from local_artifacts.templates import (
    get_sample_data,
    get_template_required_media_aliases,
    get_template_schema,
    list_templates,
    render_template,
)


def _write_utf8_stdout(text: str) -> None:
    """Write UTF-8 text to stdout safely even when Windows ``PYTHONUTF8`` is unset."""
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(text.encode("utf-8"))
        buf.flush()
    else:
        sys.stdout.write(text)


def _read_utf8_stdin() -> str:
    """Read stdin as UTF-8 (handling optional BOM) even when Windows ``PYTHONUTF8`` is unset."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8-sig")
    raw = sys.stdin.read()
    return raw[1:] if raw.startswith("\ufeff") else raw


def load_template_data(
    data_file: str | None,
    *,
    sample: bool = False,
    template_name: str = "",
    data_flag: str = "--data-file",
    sample_flag: str | None = "--sample",
) -> dict[str, Any]:
    """Load template input JSON from a UTF-8(-BOM) file or stdin ``-``, or from ``sample``."""
    if sample:
        return get_sample_data(template_name)
    cleaned = (data_file or "").strip()
    if not cleaned:
        if sample_flag:
            raise ValueError(f"Provide template JSON via {data_flag} <path|-> or pass {sample_flag}.")
        raise ValueError(f"Provide template JSON via {data_flag} <path|->.")
    raw = _read_utf8_stdin() if cleaned == "-" else Path(cleaned).read_text(encoding="utf-8-sig")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in template data: {exc}") from exc
    if not isinstance(parsed, dict):
        raise TypeError("Template data must be a JSON object.")
    return parsed


def validate_template_media_aliases(
    template_name: str,
    data: dict[str, Any],
    media_specs: Sequence[str] | None,
) -> None:
    """Fail fast when a validated template spec references ``media:<alias>`` not supplied via ``--media``."""
    required_aliases = get_template_required_media_aliases(template_name, data)
    if not required_aliases:
        return
    provided: set[str] = set()
    for spec in media_specs or ():
        alias, path = parse_media_spec(spec)
        provided.add(alias)
        provided.add(path.name)
    missing = [alias for alias in required_aliases if alias not in provided]
    if missing:
        missing_str = ", ".join(missing)
        raise ValueError(
            f"Template references unresolved media alias(es): {missing_str}. "
            "Pass matching '--media <alias>=<file_path>' flags in this command, "
            "or reference existing uploaded media via canonical '/media/<artifact_id>/<media_id>' paths."
        )


def resolve_html_from_template_args(
    template_name: str | None,
    template_data_file: str | None,
    *,
    template_sample: bool = False,
    allow_sample: bool = False,
    html_arg: str | None,
    html_file: str | None,
    media_specs: Sequence[str] | None = None,
) -> str | None:
    """Render HTML from ``--template`` when provided, guarding against conflicting or unsafe flags."""
    if not template_name:
        if template_data_file is not None:
            raise ValueError("--template-data requires --template <name>.")
        if template_sample:
            raise ValueError("--template-sample requires --template <name>.")
        return None
    if html_arg is not None or html_file is not None:
        raise ValueError("Do not combine --template with --html or --html-file.")
    if template_sample and not allow_sample:
        raise ValueError("--template-sample is not allowed on update; pass --template-data <path|->.")
    if template_sample and template_data_file is not None:
        raise ValueError("Do not combine --template-sample with --template-data.")
    data = load_template_data(
        template_data_file,
        sample=template_sample,
        template_name=template_name,
        data_flag="--template-data",
        sample_flag="--template-sample" if allow_sample else None,
    )
    rendered = render_template(template_name, data)
    validate_template_media_aliases(template_name, data, media_specs)
    return rendered


def cmd_template(args: argparse.Namespace, print_result: Callable[..., None]) -> int:
    """Dispatch ``local-artifacts template <list|schema|sample|render>``."""
    action = args.template_command
    if action == "list":
        entries = [t.to_dict() for t in list_templates()]
        if args.json:
            print_result({"templates": entries}, as_json=True)
        else:
            lines: list[str] = []
            for entry in entries:
                lines.append(f"{entry['name']}: {entry['title']}\n")
                lines.append(f"  {entry['description']}\n")
            _write_utf8_stdout("".join(lines))
        return 0

    if action == "schema":
        schema = get_template_schema(args.name)
        _write_utf8_stdout(json.dumps(schema, indent=2, ensure_ascii=False) + "\n")
        return 0

    if action == "sample":
        sample_data = get_sample_data(args.name)
        _write_utf8_stdout(json.dumps(sample_data, indent=2, ensure_ascii=False) + "\n")
        return 0

    if action == "render":
        data = load_template_data(args.data_file, sample=args.sample, template_name=args.name)
        rendered = render_template(args.name, data)
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered, encoding="utf-8")
            if args.json:
                print_result(
                    {"ok": True, "template": args.name, "output": str(out_path), "bytes": len(rendered.encode("utf-8"))},
                    as_json=True,
                )
            else:
                _write_utf8_stdout(
                    f"Wrote {args.name} HTML to {out_path} ({len(rendered.encode('utf-8'))} bytes)\n"
                )
        elif args.json:
            _write_utf8_stdout(
                json.dumps(
                    {"ok": True, "template": args.name, "html": rendered, "bytes": len(rendered.encode("utf-8"))},
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n"
            )
        else:
            _write_utf8_stdout(rendered)
        return 0

    raise ValueError(f"Unknown template subcommand: {action!r}")


def register_template_subparser(
    subparsers: Any,
    handler: Callable[[argparse.Namespace], int],
) -> None:
    """Register offline ``local-artifacts template ...`` subcommands on the root CLI parser."""
    p_tpl = subparsers.add_parser("template", help="List, inspect, or render built-in artifact templates.")
    tpl_sub = p_tpl.add_subparsers(dest="template_command", required=True)

    p_list = tpl_sub.add_parser("list", help="List available built-in artifact templates.")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_list.set_defaults(func=handler)

    p_schema = tpl_sub.add_parser("schema", help="Print the JSON Schema for a built-in template.")
    p_schema.add_argument("name", help="Template name (e.g. review-gallery).")
    p_schema.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_schema.set_defaults(func=handler)

    p_sample = tpl_sub.add_parser("sample", help="Print a sample JSON spec for a built-in template.")
    p_sample.add_argument("name", help="Template name (e.g. review-gallery).")
    p_sample.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_sample.set_defaults(func=handler)

    p_render = tpl_sub.add_parser("render", help="Render a built-in template into standalone HTML.")
    p_render.add_argument("name", help="Template name (e.g. review-gallery).")
    src_group = p_render.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--data-file", help="Path to template JSON spec file, or '-' for stdin.")
    src_group.add_argument("--sample", action="store_true", help="Render using the built-in sample spec.")
    p_render.add_argument("--output", "-o", help="Write rendered HTML to this file instead of stdout.")
    p_render.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_render.set_defaults(func=handler)
