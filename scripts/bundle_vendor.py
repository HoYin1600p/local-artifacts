#!/usr/bin/env python3
"""Download and verify pinned third-party browser libraries for offline serving.

Usage:
    python scripts/bundle_vendor.py                    # Download pinned libs, manifest, and notices
    python scripts/bundle_vendor.py --refresh-notices  # Fetch exact upstream license texts only
    python scripts/bundle_vendor.py --verify           # Strictly offline SHA-256 verification
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = REPO_ROOT / "src" / "local_artifacts" / "resources" / "vendor"
MANIFEST_PATH = VENDOR_DIR / "vendor-manifest.json"
NOTICES_PATH = VENDOR_DIR / "THIRD_PARTY_NOTICES.md"
MANIFEST_VERSION = 1


@dataclass(frozen=True)
class VendorSpec:
    alias: str
    display_name: str
    version: str
    base_name: str
    source_url: str
    license_id: str
    license_url: str
    homepage: str
    global_symbol: str


PINNED_LIBRARIES: tuple[VendorSpec, ...] = (
    VendorSpec(
        alias="chartjs",
        display_name="Chart.js",
        version="4.4.8",
        base_name="chart.umd",
        source_url="https://cdn.jsdelivr.net/npm/chart.js@4.4.8/dist/chart.umd.min.js",
        license_id="MIT",
        license_url="https://cdn.jsdelivr.net/npm/chart.js@4.4.8/LICENSE.md",
        homepage="https://www.chartjs.org/",
        global_symbol="Chart",
    ),
    VendorSpec(
        alias="marked",
        display_name="Marked",
        version="15.0.7",
        base_name="marked.umd",
        source_url="https://cdn.jsdelivr.net/npm/marked@15.0.7/marked.min.js",
        license_id="MIT",
        license_url="https://cdn.jsdelivr.net/npm/marked@15.0.7/LICENSE.md",
        homepage="https://marked.js.org/",
        global_symbol="marked",
    ),
    VendorSpec(
        alias="mermaid",
        display_name="Mermaid",
        version="11.4.1",
        base_name="mermaid",
        source_url="https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.min.js",
        license_id="MIT",
        license_url="https://cdn.jsdelivr.net/npm/mermaid@11.4.1/LICENSE",
        homepage="https://mermaid.js.org/",
        global_symbol="mermaid",
    ),
    VendorSpec(
        alias="lucide",
        display_name="Lucide",
        version="0.475.0",
        base_name="lucide.umd",
        source_url="https://cdn.jsdelivr.net/npm/lucide@0.475.0/dist/umd/lucide.min.js",
        license_id="ISC",
        license_url="https://cdn.jsdelivr.net/npm/lucide@0.475.0/LICENSE",
        homepage="https://lucide.dev/",
        global_symbol="lucide",
    ),
)

_SPEC_BY_ALIAS = {spec.alias: spec for spec in PINNED_LIBRARIES}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _download_bytes(url: str, timeout: float = 30.0) -> bytes:
    """Download bytes strictly over HTTPS, following up to 3 HTTPS-only redirects."""
    current_url = url
    headers = {"User-Agent": "local-artifacts-vendor-bundler/1.0"}
    for _ in range(4):
        parsed = urlsplit(current_url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ValueError(f"Refusing non-HTTPS vendor URL: {current_url}")
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        conn = http.client.HTTPSConnection(parsed.hostname, port=parsed.port or 443, timeout=timeout)
        try:
            conn.request("GET", target, headers=headers)
            resp = conn.getresponse()
            if resp.status in {301, 302, 303, 307, 308}:
                location = resp.getheader("Location")
                resp.read()
                if not location:
                    raise RuntimeError(f"HTTP {resp.status} redirect without Location for {current_url}")
                current_url = urljoin(current_url, location)
                continue
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} while fetching {current_url}")
            return resp.read()
        finally:
            conn.close()
    raise RuntimeError(f"Too many redirects while fetching {url}")


def _fetch_license_texts(aliases: list[str]) -> dict[str, str]:
    texts: dict[str, str] = {}
    for alias in aliases:
        spec = _SPEC_BY_ALIAS[alias]
        raw = _download_bytes(spec.license_url)
        normalized = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not normalized:
            raise RuntimeError(f"Empty license file fetched for {alias} from {spec.license_url}")
        texts[alias] = normalized
    return texts


def _write_notices(entries: dict[str, dict[str, Any]], license_texts: dict[str, str]) -> None:
    lines = [
        "# Third-Party Vendor Notices",
        "",
        "The JavaScript files in this directory are vendored for offline, CSP-restricted",
        "sandboxed artifact rendering. Each filename includes the first 8 hex characters",
        "of its SHA-256 digest for immutable caching.",
        "",
        "| Alias | Library | Version | License | Filename | Global | Source |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for alias in sorted(entries):
        item = entries[alias]
        lines.append(
            f"| `{alias}` | {item['display_name']} | {item['version']} | "
            f"{item['license']} | `{item['filename']}` | `{item['global_symbol']}` | "
            f"<{item['source_url']}> |"
        )
    lines.extend(["", "## Full Verbatim License Texts", ""])
    for alias in sorted(entries):
        item = entries[alias]
        spec = _SPEC_BY_ALIAS[alias]
        lines.extend(
            [
                f"### {item['display_name']} {item['version']} ({item['license']})",
                "",
                f"Homepage: <{spec.homepage}>  ",
                f"License source: <{spec.license_url}>",
                "",
                "```text",
                license_texts[alias],
                "```",
                "",
            ]
        )
    NOTICES_PATH.write_text("\n".join(lines), encoding="utf-8", newline="\n")


def refresh_notices() -> int:
    if not MANIFEST_PATH.is_file():
        print(f"ERROR: Missing manifest at {MANIFEST_PATH}", file=sys.stderr)
        return 1
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    libraries = manifest.get("libraries")
    if not isinstance(libraries, dict) or not libraries:
        print("ERROR: Manifest has no libraries entries.", file=sys.stderr)
        return 1
    aliases = sorted(libraries.keys())
    try:
        license_texts = _fetch_license_texts(aliases)
    except (http.client.HTTPException, OSError, RuntimeError, ValueError, KeyError) as exc:
        print(f"ERROR: Failed to fetch upstream license texts: {exc}", file=sys.stderr)
        return 1
    _write_notices(libraries, license_texts)
    # Normalize manifest line endings to LF as well.
    MANIFEST_PATH.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"Updated {NOTICES_PATH} with verbatim upstream license texts for {len(aliases)} libraries.")
    return 0


def bundle() -> int:
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    existing_js = set(VENDOR_DIR.glob("*.js"))
    keep_js: set[Path] = set()
    libraries: dict[str, dict[str, Any]] = {}
    license_texts: dict[str, str] = {}

    for spec in PINNED_LIBRARIES:
        print(f"Downloading {spec.display_name} {spec.version} from {spec.source_url} ...")
        try:
            content = _download_bytes(spec.source_url)
            lic_raw = _download_bytes(spec.license_url)
        except (http.client.HTTPException, OSError, RuntimeError, ValueError) as exc:
            print(f"ERROR: Failed to download {spec.alias}: {exc}", file=sys.stderr)
            return 1

        if len(content) < 1024:
            print(
                f"ERROR: Downloaded file for {spec.alias} is unexpectedly small ({len(content)} bytes).",
                file=sys.stderr,
            )
            return 1

        lic_text = lic_raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not lic_text:
            print(f"ERROR: Empty license text for {spec.alias}.", file=sys.stderr)
            return 1
        license_texts[spec.alias] = lic_text

        digest = _sha256_bytes(content)
        hash8 = digest[:8]
        filename = f"{spec.base_name}.{hash8}.min.js"
        out_path = VENDOR_DIR / filename
        out_path.write_bytes(content)
        keep_js.add(out_path)

        libraries[spec.alias] = {
            "alias": spec.alias,
            "display_name": spec.display_name,
            "version": spec.version,
            "filename": filename,
            "sha256": digest,
            "size_bytes": len(content),
            "license": spec.license_id,
            "license_url": spec.license_url,
            "homepage": spec.homepage,
            "source_url": spec.source_url,
            "global_symbol": spec.global_symbol,
            "legacy_paths": list(
                dict.fromkeys(
                    [
                        f"/vendor/{spec.alias}.js",
                        f"/vendor/{spec.alias}.min.js",
                        f"/vendor/{spec.base_name}.js",
                        f"/vendor/{spec.base_name}.min.js",
                    ]
                )
            ),
        }
        print(f"  -> {filename} ({len(content)} bytes, sha256={hash8}...)")

    # Remove stale unreferenced .js files in vendor dir
    for old_file in existing_js - keep_js:
        old_file.unlink()
        print(f"  removed stale {old_file.name}")

    manifest: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "libraries": libraries,
    }
    MANIFEST_PATH.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    _write_notices(libraries, license_texts)
    print(f"Wrote {MANIFEST_PATH} and {NOTICES_PATH}")
    return 0


def verify() -> int:
    if not MANIFEST_PATH.is_file():
        print(f"ERROR: Missing manifest at {MANIFEST_PATH}", file=sys.stderr)
        return 1
    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"ERROR: Invalid JSON in {MANIFEST_PATH}: {exc}", file=sys.stderr)
        return 1

    libraries = manifest.get("libraries")
    if not isinstance(libraries, dict) or not libraries:
        print("ERROR: Manifest has no libraries entries.", file=sys.stderr)
        return 1

    expected_aliases = {spec.alias for spec in PINNED_LIBRARIES}
    if set(libraries.keys()) != expected_aliases:
        print(
            f"ERROR: Manifest aliases mismatch: got {sorted(libraries.keys())}, expected {sorted(expected_aliases)}",
            file=sys.stderr,
        )
        return 1

    errors: list[str] = []
    expected_filenames: set[str] = set()
    for alias, entry in sorted(libraries.items()):
        filename = str(entry.get("filename", ""))
        expected_sha = str(entry.get("sha256", "")).lower()
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            errors.append(f"{alias}: invalid filename {filename!r}")
            continue
        expected_filenames.add(filename)
        file_path = VENDOR_DIR / filename
        if not file_path.is_file():
            errors.append(f"{alias}: missing file {file_path}")
            continue
        raw = file_path.read_bytes()
        actual_sha = _sha256_bytes(raw)
        if actual_sha != expected_sha:
            errors.append(f"{alias}: sha256 mismatch for {filename} (expected {expected_sha}, got {actual_sha})")
            continue
        print(f"OK {alias}: {filename} ({len(raw)} bytes, sha256={actual_sha[:12]}...)")

    actual_js_files = {p.name for p in VENDOR_DIR.glob("*.js")}
    extra = sorted(actual_js_files - expected_filenames)
    if extra:
        errors.append(f"Unexpected extra JS files in vendor dir: {extra}")

    if not NOTICES_PATH.is_file():
        errors.append(f"Missing {NOTICES_PATH}")
    else:
        notices_text = NOTICES_PATH.read_text(encoding="utf-8")
        for spec in PINNED_LIBRARIES:
            heading = f"### {spec.display_name} {spec.version} ({spec.license_id})"
            if heading not in notices_text:
                errors.append(f"THIRD_PARTY_NOTICES.md missing verbatim section {heading!r}")
        if "## Full Verbatim License Texts" not in notices_text:
            errors.append("THIRD_PARTY_NOTICES.md missing '## Full Verbatim License Texts' section")

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(f"Vendor verification passed ({len(libraries)} libraries verified offline).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Bundle or verify pinned vendor JS assets.")
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Offline mode: verify all files match SHA-256 digests in vendor-manifest.json.",
    )
    parser.add_argument(
        "--refresh-notices",
        action="store_true",
        help="Fetch exact upstream license texts and regenerate THIRD_PARTY_NOTICES.md.",
    )
    args = parser.parse_args()
    if args.verify:
        return verify()
    if args.refresh_notices:
        return refresh_notices()
    return bundle()


if __name__ == "__main__":
    raise SystemExit(main())
