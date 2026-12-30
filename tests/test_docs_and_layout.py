"""Guards for repository layout, imports and documentation.

These catch mistakes that the rest of the suite cannot see: lazy imports that
only fail when an endpoint is called (and are often swallowed by a broad
`except`), docs that link to files that were moved or deleted, and a CLI
reference that no longer matches the parser.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import subprocess
import sys

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC = os.path.join(REPO, "src")


def _tracked(pattern: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", pattern], cwd=REPO, capture_output=True, text=True, check=False
    ).stdout
    return [line for line in out.splitlines() if line]


def _python_files(root: str):
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if name.endswith(".py"):
                yield os.path.join(folder, name)


def _module_name(path: str) -> str:
    rel = os.path.relpath(path, SRC)[:-3].replace(os.sep, ".")
    return rel[: -len(".__init__")] if rel.endswith(".__init__") else rel


def test_every_relative_import_in_src_resolves():
    """Includes imports inside functions, which only run when a route is hit."""
    broken = []
    for path in _python_files(os.path.join(SRC, "yt_clipping")):
        module = _module_name(path)
        package = module if path.endswith("__init__.py") else module.rsplit(".", 1)[0]
        tree = ast.parse(open(path, encoding="utf-8").read(), filename=path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                base = package.split(".")
                if node.level > 1:
                    base = base[: -(node.level - 1)]
                target = ".".join(base + ([node.module] if node.module else []))
                try:
                    found = importlib.util.find_spec(target) is not None
                except ModuleNotFoundError:
                    found = False
                if not found:
                    broken.append(f"{os.path.relpath(path, REPO)}:{node.lineno} -> {target}")
    assert not broken, "Unresolvable relative imports:\n" + "\n".join(broken)


def test_trending_router_fallback_returns_videos():
    from yt_clipping.web.routers import trending

    assert trending._get_curated_10m_fallback(3), "fallback list is empty: check the lazy import"


def test_no_stray_python_modules_at_repo_root():
    root_py = [f for f in _tracked("*.py") if "/" not in f]
    assert root_py == [], f"Put code under src/yt_clipping/, not the repo root: {root_py}"


def test_cli_reference_is_up_to_date():
    sys.path.insert(0, os.path.join(REPO, "scripts"))
    try:
        import gen_cli_reference
    finally:
        sys.path.pop(0)
    expected = gen_cli_reference.render()
    actual = open(os.path.join(REPO, "docs", "CLI_REFERENCE.md"), encoding="utf-8").read()
    # Python versions wrap argparse help differently, so compare the words, not the layout.
    def words(text: str) -> list[str]:
        return text.split()

    assert words(actual) == words(expected), (
        "docs/CLI_REFERENCE.md is stale: run `python scripts/gen_cli_reference.py`"
    )


_LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")


@pytest.mark.parametrize("doc", [d for d in _tracked("*.md") if not d.startswith("frontend/node_modules")])
def test_markdown_relative_links_resolve(doc):
    text = open(os.path.join(REPO, doc), encoding="utf-8").read()
    base = os.path.dirname(os.path.join(REPO, doc))
    missing = []
    for target in _LINK.findall(text):
        if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", target) or target.startswith("/"):
            continue
        if not os.path.exists(os.path.normpath(os.path.join(base, target))):
            missing.append(target)
    assert not missing, f"{doc} links to missing files: {missing}"


def test_docs_hub_and_landing_links_point_at_real_docs():
    web = os.path.join(SRC, "yt_clipping", "web")
    docs_html = open(os.path.join(web, "docs.html"), encoding="utf-8").read()
    landing = open(os.path.join(web, "landing.html"), encoding="utf-8").read()
    names = set(re.findall(r"loadDoc\('([^']+)'\)", docs_html))
    names |= set(re.findall(r'href="/docs/([^"#]+)"', landing))
    # The docs routes serve files from docs/ by basename only, plus the root README.
    missing = sorted(
        n for n in names if n != "README.md" and not os.path.isfile(os.path.join(REPO, "docs", n))
    )
    assert names and not missing, f"Docs hub or landing page links to missing docs: {missing}"
