"""Regenerate docs/CLI_REFERENCE.md from the real `yt-clip` argument parser.

Run from the repo root after changing any CLI command:

    python scripts/gen_cli_reference.py

`tests/test_docs_and_layout.py` fails when the committed file is out of date.
"""

from __future__ import annotations

import argparse
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
OUTPUT = os.path.join(REPO_ROOT, "docs", "CLI_REFERENCE.md")

HEADER = """# `yt-clip` command reference

Generated from the argument parser by `scripts/gen_cli_reference.py`. Do not edit by hand.
Run `yt-clip <command> --help` for the same text in a terminal.

Paths in the defaults (such as `data/jobs.db`) are relative to the folder you run
the command from, so run `yt-clip` from the repo root.
"""


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:  # argparse has no public API for this
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _summaries(parser: argparse.ArgumentParser) -> dict[str, str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return {a.dest: (a.help or "") for a in action._choices_actions}
    return {}


def _help(parser: argparse.ArgumentParser) -> str:
    # A fixed width keeps the output identical on every terminal.
    os.environ["COLUMNS"] = "100"
    return parser.format_help().rstrip()


def _walk(name: str, parser: argparse.ArgumentParser, depth: int, out: list[str]) -> None:
    out.append(f"{'#' * depth} `{name}`\n")
    out.append("```text")
    out.append(_help(parser))
    out.append("```\n")
    for child_name, child in _subparsers(parser).items():
        _walk(f"{name} {child_name}", child, min(depth + 1, 4), out)


def render() -> str:
    sys.path.insert(0, os.path.join(REPO_ROOT, "src"))
    from yt_clipping.cli.parser import build_parser

    root = build_parser()
    root.prog = "yt-clip"
    out = [HEADER, "## Commands\n"]
    commands = _subparsers(root)
    summaries = _summaries(root)
    for name in commands:
        anchor = f"yt-clip-{name}".replace("_", "-")
        out.append(f"- [`{name}`](#{anchor}): {summaries.get(name, '')}".rstrip(": "))
    out.append("")
    out.append("## `yt-clip`\n")
    out.append("```text")
    out.append(_help(root))
    out.append("```\n")
    for name, sub in commands.items():
        _walk(f"yt-clip {name}", sub, 3, out)
    return "\n".join(out).rstrip() + "\n"


if __name__ == "__main__":
    with open(OUTPUT, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render())
    print(f"Wrote {os.path.relpath(OUTPUT, REPO_ROOT)}")
