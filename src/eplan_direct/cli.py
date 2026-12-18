"""Inspect, preview and edit existing EPLAN projects offline."""

import argparse
import json
import math
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from .analysis import audit, in_frame
from .edit import apply_edits, load_plan
from .model import Project
from .reader import read_project
from .render import render_pdf
from .source import ProjectError
from .staging import source_revision


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eplan-direct", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    descriptions = {
        "summary": "Count records and pages per group",
        "pages": "Show page IDs, local page numbers and properties",
        "functions": "Show symbols, designations, properties and port indices",
        "texts": "Show raw graphical text instances",
        "connections": "Show both ends of connection records",
        "audit": "Report review candidates for whole page groups",
        "render": "Render a new approximate vector PDF from the project",
        "revision": "Print an empty edit plan bound to the current source",
        "edit": "Apply a checked JSON plan to a new project copy",
    }
    for name, description in descriptions.items():
        cmd = commands.add_parser(name, help=description, description=description)
        cmd.add_argument("source", type=Path, help=".zw1, .elk or table directory")
        if name in ("summary", "revision"):
            continue
        if name == "edit":
            cmd.add_argument("destination", type=Path, help="New .zw1 or database directory")
            cmd.add_argument("--plan", type=Path, required=True, help="UTF-8 JSON edit plan")
            continue
        if name == "render":
            cmd.add_argument("destination", type=Path, help="New .pdf file")
            cmd.add_argument(
                "--check-text", action="store_true", help="Report overlapping text in the JSON"
            )
            cmd.add_argument(
                "--page-id", type=int, action="append", help="Select a Page ID (repeatable)"
            )
            cmd.add_argument(
                "--strike",
                type=int,
                action="append",
                default=[],
                metavar="FUNCTION_ID",
                help="Overlay a slash in the PDF only (repeatable)",
            )
        cmd.add_argument("--group", help="Exact page group")
        if name != "audit":
            cmd.add_argument("--page", help="Local page number, kept as a string")
        if name in ("functions", "connections"):
            cmd.add_argument("--tag", help="Exact function designation")
        if name in ("functions", "texts", "audit", "render"):
            cmd.add_argument(
                "--frame",
                nargs=2,
                type=float,
                metavar=("WIDTH", "HEIGHT"),
                help="Override the plot frame with a rectangle in mm"
                if name == "render"
                else "Keep placements inside [0, width] x [0, height] in mm",
            )
        if name == "texts":
            cmd.add_argument("--contains", help="Case-insensitive literal substring")
        if name == "audit":
            cmd.add_argument(
                "--expect-ports",
                nargs=2,
                type=int,
                action="append",
                metavar=("DEFINITION", "COUNT"),
                default=[],
                help="Check a known symbol definition against a port count (repeatable)",
            )
    return parser


def _query(project: Project, args: argparse.Namespace) -> dict | list:
    if args.command == "summary":
        return {
            "pages": len(project.pages),
            "groups": dict(sorted(Counter(p.group for p in project.pages.values()).items())),
            "functions": len(project.functions),
            "texts": len(project.texts),
            "connections": len(project.connections),
        }
    if args.group is not None and not any(p.group == args.group for p in project.pages.values()):
        raise ProjectError("No such page group")
    frame = tuple(args.frame) if getattr(args, "frame", None) else None
    if args.command == "audit":
        return [
            asdict(f)
            for f in audit(
                project, group=args.group, frame=frame, expected_ports=dict(args.expect_ports)
            )
        ]

    def selected(key: int) -> bool:
        if args.group is None and args.page is None:
            return True
        page = project.pages.get(key)
        return (
            page is not None
            and (args.group is None or page.group == args.group)
            and (args.page is None or page.number == args.page)
        )

    if args.command == "pages":
        return [asdict(p) for p in project.pages.values() if selected(p.id)]
    if args.command == "functions":
        return [
            {**asdict(f), "ports": sorted(project.ports(f.id))}
            for f in project.functions.values()
            if selected(f.page_id)
            and in_frame(f, frame)
            and (args.tag is None or f.tag == args.tag)
        ]
    if args.command == "texts":
        needle = (args.contains or "").casefold()
        return [
            asdict(t)
            for t in project.texts.values()
            if selected(t.page_id) and in_frame(t, frame) and needle in t.raw.casefold()
        ]
    # Restrict by the symbol's page for tag lookups, retaining incident cross-page links.
    if args.tag is not None:
        links = {
            c.id: c
            for f in project.find(args.tag)
            if selected(f.page_id)
            for c in project.links(f.id)
        }
        return [asdict(c) for c in links.values()]
    return [asdict(c) for c in project.connections.values() if selected(c.page_id)]


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if getattr(args, "frame", None) and not all(math.isfinite(v) and v > 0 for v in args.frame):
        parser.error("Frame dimensions must be positive and finite")
    counts = getattr(args, "expect_ports", [])
    if any(d < 0 or n < 0 for d, n in counts) or len(dict(counts)) != len(counts):
        parser.error("Use nonnegative numbers and one count per definition")
    try:
        if args.command == "revision":
            result = {"revision": source_revision(args.source), "changes": []}
        elif args.command == "edit":
            result = apply_edits(args.source, args.destination, load_plan(args.plan))
        elif args.command == "render":
            result = render_pdf(
                args.source,
                args.destination,
                group=args.group,
                page=args.page,
                page_ids=args.page_id,
                strike=args.strike,
                frame=tuple(args.frame) if args.frame else None,
                check_text=args.check_text,
            )
        else:
            result = _query(read_project(args.source), args)
    except (ProjectError, OSError) as exc:
        print(f"eplan-direct: {exc}", file=sys.stderr)
        return 2
    # UTF-8 even on a Windows console with a different system code page.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0
