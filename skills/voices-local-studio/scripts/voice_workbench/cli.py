"""Command line for the offline design-pack audit."""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

from .audit_packs import audit_jsonl, audit_txt
from .audit_rows import audit_description
from .contracts import AuditItem, WorkbenchError, is_unicode_text
from .report import json_report, summarize, text_report


def build_parser() -> argparse.ArgumentParser:
    """Build the parser: `audit` is the only command."""
    parser = argparse.ArgumentParser(
        description=(
            "Offline check of Voices design rows: whether each row will run, and whether a description "
            "names someone to imitate. It judges no style."
        )
    )
    commands = parser.add_subparsers(dest="command", required=True)
    audit = commands.add_parser("audit", help="Check a JSONL or TXT pack, or one --instruct description.")
    source = audit.add_mutually_exclusive_group(required=True)
    source.add_argument("pack", type=Path, nargs="?", help="JSONL or TXT pack, as design-batch reads it.")
    source.add_argument("--instruct", help="One description, as design --instruct takes it.")
    audit.add_argument("--default-text", help="The shared reference line given to design-batch --text.")
    audit.add_argument("--json", action="store_true", help="Write one JSON document to stdout.")
    audit.add_argument("--strict-imitation", action="store_true", help="Make imitation warnings errors.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the audit; exit 1 when it finds an error and 2 when it cannot read its input."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        # A row can carry text stdout cannot encode, such as a lone surrogate from a JSON escape.
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.instruct is not None and args.default_text is not None:
        parser.error("--default-text applies to a pack, not to --instruct")
    if args.default_text is not None and not args.default_text.strip():
        parser.error("--default-text is blank; design-batch refuses a blank --text, so leave it out or write the line")
    if args.default_text is not None and not is_unicode_text(args.default_text):
        parser.error("--default-text is not Unicode text (its bytes were not UTF-8); design-batch refuses such --text")
    try:
        items, input_kind = _audit(args.pack, args.instruct, args.default_text, args.strict_imitation)
    except WorkbenchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    summary = summarize(items)
    if args.json:
        print(json_report(input_kind, args.strict_imitation, summary, items))
    else:
        print(text_report(input_kind, summary, items))
    return 1 if summary["errors"] else 0


def _audit(
    pack: Path | None, instruct: str | None, default_text: str | None, strict_imitation: bool
) -> tuple[list[AuditItem], str]:
    if pack is None:
        return [audit_description("inline", instruct or "", strict_imitation)], "inline"
    suffix = pack.suffix.lower()
    if suffix == ".jsonl":
        return audit_jsonl(pack, default_text, strict_imitation), "jsonl"
    if suffix == ".txt":
        return audit_txt(pack, default_text, strict_imitation), "txt"
    raise WorkbenchError(f"Unsupported audit input '{suffix}'. Use a .jsonl or .txt pack, or --instruct.")
