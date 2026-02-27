#!/usr/bin/env python3
"""Deterministic PolyTrack web extractor + integrity verifier.

Focuses on real runtime assets (bundles, images, fonts, wasm), avoiding noisy false-positive refs.
"""

from __future__ import annotations

import hashlib
import html
import json
import pathlib
import re
import urllib.parse
import urllib.request

BASE_URL = "https://app-polytrack.kodub.com/0.5.2/"
OUT_DIR = pathlib.Path("/Users/crab/.openclaw/workspace/polytrack_extracted")
UA = "Mozilla/5.0 (OpenClaw PolyTrack Extractor)"

EXPECTED_CORE_SHA256 = {
    "index.html": "9b7cecdd546a5eca1ed440023f64fb485fdec07cd29a3b6b10431cfa3fcd3ad0",
    "error_screen.bundle.js": "74b2d8455a0fda6cc3ecc994ec8aebb3c33285f36af4ad1a2330343f7396abb3",
    "main.bundle.js": "5df1e8825b5c7c838a9b462d17faa6f75ea14e09496db81424b1c90b45b2995a",
    "simulation_worker.bundle.js": "cf5df51f54475892d7d0a693f205905a358a94a6698576896d326c4b5d9462d8",
    "lib/ammo.wasm.js": "7c7a01632e0f5d9e6ec0186102886de2baec34f8ce1553df7ef7f7f1cef1338e",
    "lib/ammo.wasm.wasm": "a73b547ed4289aa174bf3424b14b3cb8addc7fe708cd2636d306b72880d6ad13",
}

# Strict, runtime-relevant patterns
INDEX_REF_RE = re.compile(r'(?:src|href)=["\']([^"\']+)["\']', re.IGNORECASE)
BUNDLE_RE = re.compile(r'([A-Za-z0-9_\-/]+\.bundle\.js)')
IMAGE_RE = re.compile(r'(images/[A-Za-z0-9_\-./]+\.(?:svg|png|jpg|jpeg|webp))')
FONT_RE = re.compile(r'(forced_square\.(?:woff2?|ttf|json))')
LIB_RE = re.compile(r'(lib/[A-Za-z0-9_\-./]+\.(?:js|wasm))')


def fetch(path: str) -> tuple[int, bytes, str | None, str]:
    url = urllib.parse.urljoin(BASE_URL, path)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.status, resp.read(), resp.headers.get("content-type"), url


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def norm(path: str) -> str:
    path = html.unescape(path).strip()
    path = path.split("#", 1)[0].split("?", 1)[0]
    while path.startswith("./"):
        path = path[2:]
    if path.startswith("/"):
        path = path[1:]
    return path


def discover_from_text(text: str) -> set[str]:
    found: set[str] = set()
    for rx in (BUNDLE_RE, IMAGE_RE, FONT_RE, LIB_RE):
        for m in rx.findall(text):
            p = norm(m)
            if p:
                found.add(p)
    return found


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    files_to_fetch: set[str] = set()

    # 1) Index first
    status, index_bytes, content_type, url = fetch("")
    if status != 200:
        raise RuntimeError(f"Failed to fetch index: status={status} url={url}")

    index_text = index_bytes.decode("utf-8", errors="replace")
    files_to_fetch.add("index.html")

    # Parse direct refs from index
    for raw in INDEX_REF_RE.findall(index_text):
        p = norm(raw)
        if p:
            files_to_fetch.add(p)

    # 2) Ensure core entry/runtime files are present
    files_to_fetch.update({
        "error_screen.bundle.js",
        "main.bundle.js",
        "lib/ammo.wasm.wasm",  # loaded by lib/ammo.wasm.js at runtime
    })

    # 3) Fetch the two core bundles and discover runtime assets
    bundle_texts: dict[str, str] = {}
    for b in ["error_screen.bundle.js", "main.bundle.js"]:
        _, data, _, _ = fetch(b)
        txt = data.decode("utf-8", errors="replace")
        bundle_texts[b] = txt
        files_to_fetch.update(discover_from_text(txt))

    # 4) If worker discovered, fetch and scan it too
    if "simulation_worker.bundle.js" in files_to_fetch:
        _, data, _, _ = fetch("simulation_worker.bundle.js")
        txt = data.decode("utf-8", errors="replace")
        bundle_texts["simulation_worker.bundle.js"] = txt
        files_to_fetch.update(discover_from_text(txt))

    # 5) Ignore known nonexistent optional draco artifacts in this build
    files_to_fetch.discard("draco_decoder.js")
    files_to_fetch.discard("draco_wasm_wrapper.js")
    files_to_fetch.discard("draco_decoder.wasm")

    # 6) Download everything discovered
    report_files: list[dict] = []
    for path in sorted(files_to_fetch):
        source_path = "" if path == "index.html" else path
        status, data, ctype, resolved_url = fetch(source_path)
        digest = sha256(data)

        out_path = OUT_DIR / path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)

        report_files.append(
            {
                "path": path,
                "url": resolved_url,
                "status": status,
                "bytes": len(data),
                "contentType": ctype,
                "sha256": digest,
            }
        )

    # 7) Core verification
    by_path = {f["path"]: f for f in report_files}
    core = {}
    all_core_match = True
    for path, expected in EXPECTED_CORE_SHA256.items():
        entry = by_path.get(path)
        actual = entry["sha256"] if entry else None
        status = entry["status"] if entry else None
        match = actual == expected
        if not match:
            all_core_match = False
        core[path] = {
            "status": status,
            "expected_sha256": expected,
            "actual_sha256": actual,
            "matches": match,
        }

    report = {
        "base_url": BASE_URL,
        "downloaded_count": len(report_files),
        "all_core_match": all_core_match,
        "core_verification": core,
        "files": report_files,
    }

    report_path = OUT_DIR / "extraction_report.json"
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(json.dumps({
        "downloaded_count": len(report_files),
        "all_core_match": all_core_match,
        "report": str(report_path),
    }, indent=2))

    return 0 if all_core_match else 2


if __name__ == "__main__":
    raise SystemExit(main())
