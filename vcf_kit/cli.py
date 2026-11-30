"""Command-line interface for vcf-kit."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from . import __version__
from .core import (
    Contact,
    ParseIssue,
    contacts_to_csv,
    contacts_to_json,
    csv_to_contacts,
    deduplicate,
    format_table,
    json_to_contacts,
    parse_vcf_detailed,
    search_contacts,
    serialize_vcf,
    summarize,
    validate_contacts,
)


class CLIError(Exception):
    """A user-facing command-line error."""


# ---------------------------------------------------------------------------
# Input/output helpers
# ---------------------------------------------------------------------------


def _read_text(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    data = Path(path).read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _write_output(path: Optional[str], content: str) -> None:
    if not path or path == "-":
        sys.stdout.write(content)
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def _load_vcards(paths: Sequence[str]) -> Tuple[List[Contact], List[ParseIssue]]:
    contacts: List[Contact] = []
    issues: List[ParseIssue] = []
    used_stdin = False
    for path in paths:
        if path == "-":
            if used_stdin:
                raise CLIError("standard input may only be used once")
            used_stdin = True
            text = sys.stdin.read()
            source = "<stdin>"
        else:
            text = _read_text(path)
            source = path
        result = parse_vcf_detailed(text, source=source)
        contacts.extend(result.contacts)
        issues.extend(result.issues)
    return contacts, issues


def _format_from_path(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    suffix = Path(path).suffix.lower()
    return {
        ".vcf": "vcf",
        ".vcard": "vcf",
        ".json": "json",
        ".csv": "csv",
        ".txt": "report",
        ".report": "report",
        ".md": "report",
    }.get(suffix)


def _sniff_format(text: str) -> str:
    sample = text.lstrip("﻿ \t\r\n")[:8192]
    upper = sample.upper()
    if "BEGIN:VCARD" in upper:
        return "vcf"
    if sample.startswith(("[", "{")):
        return "json"
    return "csv"


def _detect_input_format(path: str, text: str) -> str:
    suffix = Path(path).suffix.lower() if path != "-" else ""
    if suffix in (".vcf", ".vcard"):
        return "vcf"
    if suffix == ".json":
        return "json"
    if suffix == ".csv":
        return "csv"
    return _sniff_format(text)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _command_summary(args: argparse.Namespace) -> int:
    contacts, _issues = _load_vcards(args.files)
    stats = summarize(contacts)
    if args.json:
        sys.stdout.write(json.dumps(stats, indent=2) + "\n")
        return 0

    lines = [
        f"Contacts: {stats['contacts']}",
        f"Contacts with email: {stats['with_email']}",
        f"Contacts with phone: {stats['with_phone']}",
        f"Contacts with organization: {stats['with_org']}",
        f"Contacts with birthday: {stats['with_birthday']}",
        f"Estimated duplicates: {stats['duplicates']}",
    ]
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _command_search(args: argparse.Namespace) -> int:
    contacts, _issues = _load_vcards(args.files)
    matches = search_contacts(
        contacts,
        query=args.query,
        org=args.org,
        has_email=args.has_email,
        has_phone=args.has_phone,
    )

    output_format = args.format or _format_from_path(args.output) or "table"
    if output_format == "json":
        content = contacts_to_json(matches)
    elif output_format == "csv":
        content = contacts_to_csv(matches)
    elif output_format == "vcf":
        content = serialize_vcf(matches)
    else:
        content = format_table(matches)
    _write_output(args.output, content)
    return 0


def _dedup_report_text(result: object) -> str:
    lines = [
        "Deduplication report",
        "====================",
        f"Input contacts: {result.input_count}",
        f"Unique contacts: {result.unique_count}",
        f"Duplicates removed: {result.duplicate_count}",
        f"Match by: {result.by}",
        f"Merge fields: {'yes' if result.merge_fields else 'no'}",
    ]
    groups = result.duplicate_groups
    if groups:
        lines.extend(["", "Duplicate groups:"])
        for number, group in enumerate(groups, 1):
            labels: List[str] = []
            for contact in group:
                identifiers = contact.emails + contact.phones
                suffix = f" <{'; '.join(identifiers)}>" if identifiers else ""
                labels.append(contact.display_name + suffix)
            lines.append(f"  {number}. {len(group)} contacts: {', '.join(labels)}")
    return "\n".join(lines) + "\n"


def _command_dedup(args: argparse.Namespace) -> int:
    contacts, _issues = _load_vcards(args.files)
    result = deduplicate(contacts, by=args.by, merge_fields=args.merge_fields)

    output_format = args.format
    if args.report:
        if output_format and output_format != "report":
            raise CLIError("--report cannot be combined with --format")
        output_format = "report"
    if not output_format:
        output_format = _format_from_path(args.output) or "vcf"
    if output_format == "vcf":
        content = serialize_vcf(result.contacts)
    elif output_format == "json":
        content = json.dumps(result.report_dict(), indent=2, ensure_ascii=False) + "\n"
    else:
        content = _dedup_report_text(result)
    _write_output(args.output, content)
    return 0


def _command_convert(args: argparse.Namespace) -> int:
    if args.output_option and args.output:
        raise CLIError("specify the output path either positionally or with -o, not both")
    output_path = args.output_option or args.output

    text = _read_text(args.input)
    input_format = args.from_format or _detect_input_format(args.input, text)
    output_format = args.to_format or _format_from_path(output_path)
    if output_format is None:
        output_format = "json" if input_format == "vcf" else "vcf"

    supported = {
        ("vcf", "json"),
        ("vcf", "csv"),
        ("json", "vcf"),
        ("csv", "vcf"),
    }
    if (input_format, output_format) not in supported:
        raise CLIError(
            f"unsupported conversion: {input_format} -> {output_format} "
            "(supported: vcf->json, vcf->csv, json->vcf, csv->vcf)"
        )

    if input_format == "vcf":
        parsed = parse_vcf_detailed(text, source=args.input)
        for issue in parsed.errors:
            print(f"warning: {issue.format()}", file=sys.stderr)
        contacts = parsed.contacts
    elif input_format == "json":
        try:
            contacts = json_to_contacts(text)
        except (ValueError, TypeError) as exc:
            raise CLIError(f"could not parse JSON: {exc}") from exc
    else:
        try:
            contacts = csv_to_contacts(text)
        except (csv.Error, ValueError) as exc:
            raise CLIError(f"could not parse CSV: {exc}") from exc

    if output_format == "json":
        content = contacts_to_json(contacts)
    elif output_format == "csv":
        content = contacts_to_csv(contacts)
    else:
        # The reverse converters target vCard 3.0.
        content = serialize_vcf(contacts, version="3.0")
    _write_output(output_path, content)
    return 0


def _command_validate(args: argparse.Namespace) -> int:
    contacts, parse_issues = _load_vcards(args.files)
    issues = validate_contacts(contacts, parse_issues)

    if args.json:
        payload = {
            "valid": not issues,
            "contacts": len(contacts),
            "errors": [issue.as_dict() for issue in issues],
        }
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    elif issues:
        lines = [f"{len(issues)} error(s) found in {len(contacts)} contact(s):"]
        lines.extend(f"  {issue.format()}" for issue in issues)
        sys.stdout.write("\n".join(lines) + "\n")
    else:
        sys.stdout.write(f"OK: {len(contacts)} contact(s) validated; no errors.\n")
    return 1 if issues else 0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vcf-kit",
        description="Parse, search, deduplicate, validate, and convert vCard files.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    summary = subparsers.add_parser("summary", help="show contact and field counts")
    summary.add_argument("files", nargs="+", metavar="FILE", help="vCard file(s); '-' for stdin")
    summary.add_argument("--json", action="store_true", help="emit JSON")
    summary.set_defaults(func=_command_summary)

    search = subparsers.add_parser("search", help="find contacts")
    search.add_argument("files", nargs="+", metavar="FILE", help="vCard file(s); '-' for stdin")
    search.add_argument("-q", "--query", help="case-insensitive substring in FN/N/EMAIL/TEL/ORG/NOTE")
    search.add_argument("--org", help="case-insensitive organization filter")
    search.add_argument("--has-email", action="store_true", help="only contacts with an email")
    search.add_argument("--has-phone", action="store_true", help="only contacts with a phone")
    search.add_argument(
        "--format",
        "--output-format",
        dest="format",
        choices=("table", "json", "csv", "vcf"),
        help="output format (inferred from --output suffix, default: table)",
    )
    search.add_argument("-o", "--output", help="write to FILE instead of stdout")
    search.set_defaults(func=_command_search)

    dedup = subparsers.add_parser("dedup", help="deduplicate contacts")
    dedup.add_argument("files", nargs="+", metavar="FILE", help="vCard file(s); '-' for stdin")
    dedup.add_argument(
        "--by",
        choices=("email", "phone", "name", "all"),
        default="all",
        help="matching key, normalized (default: all)",
    )
    dedup.add_argument(
        "--merge-fields",
        action="store_true",
        help="merge emails, phones, notes, and other missing fields",
    )
    dedup.add_argument(
        "--format",
        "--output-format",
        dest="format",
        choices=("vcf", "report", "json"),
        help="output clean vCard, text report, or JSON report",
    )
    dedup.add_argument("--report", action="store_true", help="shortcut for --format report")
    dedup.add_argument("-o", "--output", help="write to FILE instead of stdout")
    dedup.set_defaults(func=_command_dedup)

    convert = subparsers.add_parser("convert", help="convert between vcf, csv, and json")
    convert.add_argument("input", metavar="INPUT", help="input file; '-' for stdin")
    convert.add_argument("output", nargs="?", metavar="OUTPUT", help="output file")
    convert.add_argument("-o", "--output", dest="output_option", metavar="FILE", help="output file")
    convert.add_argument(
        "--from",
        "--input-format",
        dest="from_format",
        choices=("vcf", "json", "csv"),
        help="input format (default: file extension or content)",
    )
    convert.add_argument(
        "--to",
        "--format",
        "--output-format",
        dest="to_format",
        choices=("vcf", "json", "csv"),
        help="output format (default: output extension or input-based default)",
    )
    convert.set_defaults(func=_command_convert)

    validate = subparsers.add_parser("validate", help="check vCards for common errors")
    validate.add_argument("files", nargs="+", metavar="FILE", help="vCard file(s); '-' for stdin")
    validate.add_argument("--json", action="store_true", help="emit JSON")
    validate.set_defaults(func=_command_validate)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CLIError as exc:
        print(f"vcf-kit: error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"vcf-kit: error: {exc}", file=sys.stderr)
        return 2
    except (ValueError, TypeError, csv.Error) as exc:
        print(f"vcf-kit: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
