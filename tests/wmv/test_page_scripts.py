"""Every page script must at least parse: a duplicate `const` blanked the Ideas page on 25 Nov."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src/reels_kg/wmv/static"
SCRIPT_RE = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.S | re.I)
SKIP_TYPES = ("application/json", "application/ld+json", "text/template", "importmap")


def _inline_blocks() -> list[tuple[str, str, bool]]:
    """(label, source, is_module) for every inline script in the static pages."""
    blocks = []
    for page in sorted(STATIC.glob("*.html")):
        for i, m in enumerate(SCRIPT_RE.finditer(page.read_text(encoding="utf-8")), 1):
            attrs, body = m.group("attrs"), m.group("body")
            if "src=" in attrs or not body.strip() or any(t in attrs for t in SKIP_TYPES):
                continue
            blocks.append((f"{page.name}#script{i}", body, "module" in attrs))
    return blocks


def _check(label: str, source: str, module: bool, tmp_path: Path) -> str:
    target = tmp_path / (re.sub(r"\W", "_", label) + (".mjs" if module else ".js"))
    target.write_text(source, encoding="utf-8")
    done = subprocess.run(["node", "--check", str(target)], capture_output=True, text=True, timeout=60)
    return "" if done.returncode == 0 else f"{label}: {done.stderr.strip()[:600]}"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH, so page scripts cannot be syntax-checked")
def test_should_parse_every_inline_page_script_and_static_js_file(tmp_path: Path) -> None:
    blocks = _inline_blocks()
    problems = [p for label, src, mod in blocks if (p := _check(label, src, mod, tmp_path))]
    for js in sorted(STATIC.glob("*.js")):
        done = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True, timeout=60)
        if done.returncode != 0:
            problems.append(f"{js.name}: {done.stderr.strip()[:600]}")

    assert blocks, "no inline scripts found: the extraction is broken"
    assert problems == []
