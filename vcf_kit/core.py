"""Core parsing, conversion, search, deduplication, and validation for vcf-kit.

This module intentionally uses only the Python standard library.  vCard values
are stored in their serialized (escaped) form so that a parsed card can be
written back without losing information; public helpers expose decoded values.
"""

from __future__ import annotations

import copy
import csv
import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "Contact",
    "DedupResult",
    "ParseIssue",
    "ParseResult",
    "Property",
    "ValidationIssue",
    "contacts_to_csv",
    "contacts_to_json",
    "csv_to_contacts",
    "deduplicate",
    "deduplicate_contacts",
    "escape_text",
    "json_to_contacts",
    "load_vcf",
    "merge_contacts",
    "normalize_email",
    "normalize_name",
    "normalize_phone",
    "parse_vcf",
    "parse_vcf_detailed",
    "search_contacts",
    "serialize_vcf",
    "summarize",
    "unescape_text",
    "validate_contacts",
]

_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

_SINGLE_VALUE_PROPERTIES = {"FN", "N", "ORG", "TITLE", "BDAY", "UID"}


# ---------------------------------------------------------------------------
# Escaping and unquoting helpers
# ---------------------------------------------------------------------------


def unescape_text(value: str) -> str:
    """Decode vCard TEXT escapes (``\\n``, ``\\,``, ``\\;``, ``\\\\``)."""
    out: List[str] = []
    i = 0
    while i < len(value):
        char = value[i]
        if char == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            if nxt in ("n", "N"):
                out.append("\n")
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(char)
            i += 1
    return "".join(out)


def escape_text(value: str) -> str:
    """Encode a string for use as a vCard TEXT value."""
    value = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _split_escaped(value: str, delimiter: str) -> List[str]:
    """Split on an unescaped delimiter, retaining each part's raw escapes."""
    parts: List[str] = []
    current: List[str] = []
    i = 0
    while i < len(value):
        char = value[i]
        if char == "\\" and i + 1 < len(value):
            current.append(value[i : i + 2])
            i += 2
        elif char == delimiter:
            parts.append("".join(current))
            current = []
            i += 1
        else:
            current.append(char)
            i += 1
    parts.append("".join(current))
    return parts


def _split_unquoted(value: str, delimiter: str) -> List[str]:
    """Split on a delimiter outside double quotes."""
    parts: List[str] = []
    current: List[str] = []
    quoted = False
    i = 0
    while i < len(value):
        char = value[i]
        if char == "\\" and i + 1 < len(value) and quoted:
            current.append(value[i : i + 2])
            i += 2
            continue
        if char == '"':
            quoted = not quoted
            current.append(char)
        elif char == delimiter and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    parts.append("".join(current))
    return parts


def _find_unquoted(value: str, needle: str) -> int:
    quoted = False
    i = 0
    while i < len(value):
        char = value[i]
        if char == "\\" and i + 1 < len(value) and quoted:
            i += 2
            continue
        if char == '"':
            quoted = not quoted
        elif char == needle and not quoted:
            return i
        i += 1
    return -1


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class Property:
    """One vCard content line."""

    name: str
    value: str  # serialized/escaped value
    params: Dict[str, List[str]] = field(default_factory=dict)
    group: Optional[str] = None
    line_number: int = 0

    def decoded(self) -> str:
        return unescape_text(self.value)

    def types(self) -> List[str]:
        return [item.upper() for item in self.params.get("TYPE", []) if item]

    def clone(self) -> "Property":
        return copy.deepcopy(self)


@dataclass
class Contact:
    """A parsed vCard."""

    properties: List[Property] = field(default_factory=list)
    version: str = "3.0"
    line_number: int = 0
    source: str = ""

    def properties_named(self, name: str) -> List[Property]:
        wanted = name.upper()
        return [prop for prop in self.properties if prop.name.upper() == wanted]

    def decoded_values(self, name: str) -> List[str]:
        return [prop.decoded() for prop in self.properties_named(name)]

    def first_value(self, name: str) -> str:
        for value in self.decoded_values(name):
            if value.strip():
                return value.strip()
        return ""

    @property
    def fn(self) -> str:
        return self.first_value("FN")

    @property
    def n_components(self) -> List[str]:
        props = self.properties_named("N")
        if not props:
            return ["", "", "", "", ""]
        parts = [unescape_text(part) for part in _split_escaped(props[0].value, ";")]
        return (parts + ["", "", "", "", ""])[:5]

    @property
    def name(self) -> str:
        if self.fn:
            return self.fn
        family, given, additional, prefix, suffix = self.n_components
        pieces = [prefix, given, additional, family, suffix]
        return " ".join(piece.strip() for piece in pieces if piece.strip())

    @property
    def display_name(self) -> str:
        if self.name:
            return self.name
        for value in self.emails + self.phones:
            if value:
                return value
        return "Unnamed"

    @property
    def emails(self) -> List[str]:
        return [value.strip() for value in self.decoded_values("EMAIL") if value.strip()]

    @property
    def phones(self) -> List[str]:
        return [value.strip() for value in self.decoded_values("TEL") if value.strip()]

    def typed_values(self, name: str) -> List[Tuple[str, List[str]]]:
        return [
            (prop.decoded().strip(), prop.types())
            for prop in self.properties_named(name)
            if prop.decoded().strip()
        ]

    @property
    def org(self) -> str:
        return self.first_value("ORG")

    @property
    def orgs(self) -> List[str]:
        return [value for value in self.decoded_values("ORG") if value.strip()]

    @property
    def title(self) -> str:
        return self.first_value("TITLE")

    @property
    def notes(self) -> List[str]:
        return [value for value in self.decoded_values("NOTE") if value.strip()]

    @property
    def note(self) -> str:
        return self.first_value("NOTE")

    @property
    def birthday(self) -> str:
        return self.first_value("BDAY")

    @property
    def uid(self) -> str:
        return self.first_value("UID")

    @property
    def has_email(self) -> bool:
        return bool(self.emails)

    @property
    def has_phone(self) -> bool:
        return bool(self.phones)

    def add_text(
        self,
        name: str,
        value: object,
        types: Optional[Sequence[str]] = None,
        params: Optional[Dict[str, List[str]]] = None,
    ) -> Property:
        """Append a property whose value should be TEXT-escaped."""
        merged: Dict[str, List[str]] = {}
        if params:
            for key, items in params.items():
                merged[key.upper()] = list(items)
        if types:
            merged.setdefault("TYPE", [])
            merged["TYPE"].extend(item.upper() for item in types if item)
        prop = Property(
            name=name.upper(),
            value=escape_text(str(value)),
            params=merged,
            line_number=self.line_number,
        )
        self.properties.append(prop)
        return prop

    def add_raw(
        self,
        name: str,
        raw_value: str,
        params: Optional[Dict[str, List[str]]] = None,
    ) -> Property:
        """Append a property with an already-serialized value."""
        prop = Property(
            name=name.upper(),
            value=raw_value,
            params=copy.deepcopy(params or {}),
            line_number=self.line_number,
        )
        self.properties.append(prop)
        return prop

    def set_version(self, version: str) -> None:
        self.version = str(version).strip() or "3.0"

    def clone(self) -> "Contact":
        return copy.deepcopy(self)

    def search_values(self) -> List[str]:
        values: List[str] = []
        for name in ("FN", "N", "EMAIL", "TEL", "ORG", "NOTE"):
            values.extend(self.decoded_values(name))
        return values


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


@dataclass
class ParseIssue:
    source: str
    line_number: int
    message: str
    severity: str = "error"

    def format(self) -> str:
        location = f"{self.source}:{self.line_number}" if self.line_number else self.source
        return f"{location}: {self.message}"


@dataclass
class ParseResult:
    contacts: List[Contact] = field(default_factory=list)
    issues: List[ParseIssue] = field(default_factory=list)

    @property
    def errors(self) -> List[ParseIssue]:
        return [issue for issue in self.issues if issue.severity == "error"]


def _parse_params(head: str) -> Tuple[str, Optional[str], Dict[str, List[str]]]:
    pieces = _split_unquoted(head, ";")
    first = pieces[0].strip()
    group: Optional[str] = None
    if "." in first:
        group, first = first.split(".", 1)
        group = group.strip() or None
    name = first.strip().upper()
    if not name:
        raise ValueError("missing property name")

    params: Dict[str, List[str]] = {}
    for piece in pieces[1:]:
        piece = piece.strip()
        if not piece:
            continue
        if "=" in piece:
            key, raw_values = piece.split("=", 1)
            key = key.strip().upper()
        else:
            key, raw_values = "TYPE", piece
        values = [_unquote(item) for item in _split_unquoted(raw_values, ",")]
        params.setdefault(key, []).extend(item for item in values if item != "")
    return name, group, params


def _parse_property_line(line: str, line_number: int) -> Property:
    colon = _find_unquoted(line, ":")
    if colon < 0:
        raise ValueError("content line is missing ':'")
    head, raw_value = line[:colon], line[colon + 1 :]
    name, group, params = _parse_params(head)
    return Property(
        name=name,
        value=raw_value,
        params=params,
        group=group,
        line_number=line_number,
    )


def parse_vcf_detailed(text: str, source: str = "<string>") -> ParseResult:
    """Parse all VCARD blocks in *text* and return contacts plus issues."""
    if text.startswith(chr(0xFEFF)):
        text = text[1:]
    result = ParseResult()
    unfolded: List[List[object]] = []

    # RFC line unfolding: a line beginning with SPACE or HTAB continues the
    # previous physical line.  Keep the first physical line number for errors.
    for line_number, line in enumerate(text.splitlines(), 1):
        if line.startswith((" ", "\t")):
            if unfolded:
                unfolded[-1][0] = str(unfolded[-1][0]) + line[1:]
            else:
                result.issues.append(
                    ParseIssue(source, line_number, "continuation line without a preceding line")
                )
        else:
            unfolded.append([line, line_number])

    in_block = False
    current: Optional[Contact] = None
    block_start = 0

    def finish_current(unclosed: bool = False) -> None:
        nonlocal in_block, current
        if current is None:
            in_block = False
            return
        if unclosed:
            result.issues.append(
                ParseIssue(
                    source,
                    block_start,
                    f"unclosed VCARD block starting at line {block_start}",
                )
            )
        result.contacts.append(current)
        current = None
        in_block = False

    for content_obj, line_obj in unfolded:
        content = str(content_obj)
        line_number = int(line_obj)
        stripped = content.strip()
        upper = stripped.upper()

        if upper == "BEGIN:VCARD":
            if in_block:
                result.issues.append(
                    ParseIssue(
                        source,
                        line_number,
                        f"nested BEGIN:VCARD at line {line_number}; "
                        f"block starting at line {block_start} was not closed",
                    )
                )
                result.contacts.append(current)  # type: ignore[arg-type]
                current = None
                in_block = False
            current = Contact(line_number=line_number, source=source)
            in_block = True
            block_start = line_number
            continue

        if upper == "END:VCARD":
            if not in_block:
                result.issues.append(
                    ParseIssue(source, line_number, "END:VCARD without a matching BEGIN:VCARD")
                )
            else:
                finish_current()
            continue

        if not in_block:
            if stripped:
                result.issues.append(
                    ParseIssue(source, line_number, "content outside a VCARD block")
                )
            continue

        if not stripped:
            continue

        try:
            prop = _parse_property_line(content, line_number)
        except ValueError as exc:
            result.issues.append(ParseIssue(source, line_number, str(exc)))
            continue

        if prop.name == "VERSION":
            current.version = prop.decoded().strip() or current.version  # type: ignore[union-attr]
        else:
            current.properties.append(prop)  # type: ignore[union-attr]

    if in_block:
        finish_current(unclosed=True)
    return result


def parse_vcf(text: str, source: str = "<string>") -> List[Contact]:
    """Parse VCARD blocks and return contacts (parse issues are omitted)."""
    return parse_vcf_detailed(text, source=source).contacts


def _decode_bytes(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def load_vcf(path: object) -> ParseResult:
    """Read and parse a vCard file."""
    text = _decode_bytes(Path(path).read_bytes())
    return parse_vcf_detailed(text, source=str(path))


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def _format_parameter_value(value: str) -> str:
    if not value or any(char in value for char in ',;:"') or any(char.isspace() for char in value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _format_property(prop: Property) -> str:
    head = f"{prop.group}." if prop.group else ""
    head += prop.name
    for key, values in prop.params.items():
        if not values:
            continue
        head += f";{key.upper()}=" + ",".join(_format_parameter_value(item) for item in values)
    return f"{head}:{prop.value}"


def _fold_line(line: str, limit: int = 75) -> str:
    """Fold a content line at *limit* UTF-8 octets per RFC 6350."""
    if len(line.encode("utf-8")) <= limit:
        return line
    chunks: List[str] = []
    current: List[str] = []
    current_size = 0
    max_size = limit
    for char in line:
        size = len(char.encode("utf-8"))
        if current and current_size + size > max_size:
            chunks.append("".join(current))
            current = []
            current_size = 0
            max_size = limit - 1  # continuation lines start with a space
        current.append(char)
        current_size += size
    if current:
        chunks.append("".join(current))
    return "\r\n ".join(chunks)


def serialize_vcf(contacts: Iterable[Contact], version: Optional[str] = None) -> str:
    """Serialize contacts to vCard text.  If *version* is set, force it."""
    cards: List[str] = []
    for contact in contacts:
        chosen_version = (version or contact.version or "3.0").strip()
        lines = ["BEGIN:VCARD", f"VERSION:{chosen_version}"]
        for prop in contact.properties:
            if prop.name.upper() == "VERSION":
                continue
            lines.append(_fold_line(_format_property(prop)))
        lines.append("END:VCARD")
        cards.append("\r\n".join(lines))
    if not cards:
        return ""
    return "\r\n".join(cards) + "\r\n"


# ---------------------------------------------------------------------------
# JSON conversion
# ---------------------------------------------------------------------------


def contact_to_dict(contact: Contact) -> Dict[str, object]:
    """Return a JSON-friendly representation of a contact."""
    data: Dict[str, object] = {}
    fn_props = contact.properties_named("FN")
    if fn_props or contact.fn:
        data["fn"] = contact.fn

    n_props = contact.properties_named("N")
    if n_props:
        family, given, additional, prefix, suffix = contact.n_components
        data["n"] = {
            "family": family,
            "given": given,
            "additional": additional,
            "prefix": prefix,
            "suffix": suffix,
        }

    email_entries = [
        {"value": prop.decoded(), "types": prop.types()}
        for prop in contact.properties_named("EMAIL")
    ]
    if email_entries:
        data["emails"] = email_entries

    phone_entries = [
        {"value": prop.decoded(), "types": prop.types()}
        for prop in contact.properties_named("TEL")
    ]
    if phone_entries:
        data["phones"] = phone_entries

    for key, value in (
        ("org", contact.org),
        ("title", contact.title),
        ("note", contact.note),
        ("birthday", contact.birthday),
        ("uid", contact.uid),
    ):
        if value:
            data[key] = value

    data["version"] = contact.version or "3.0"
    return data


def contacts_to_json(contacts: Iterable[Contact], indent: int = 2) -> str:
    """Serialize contacts as a JSON array."""
    payload = [contact_to_dict(contact) for contact in contacts]
    return json.dumps(payload, indent=indent, ensure_ascii=False) + "\n"


def _normalize_types(value: object) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple, set)):
        raw = [str(item) for item in value]
    else:
        raw = [str(value)]
    types: List[str] = []
    for item in raw:
        for piece in re.split(r"[,;]", item):
            piece = piece.strip()
            if piece:
                types.append(piece.upper())
    return types


def _params_for_entry(entry: Dict[str, object]) -> Dict[str, List[str]]:
    params: Dict[str, List[str]] = {}
    raw_params = entry.get("params")
    if isinstance(raw_params, dict):
        for key, value in raw_params.items():
            if isinstance(value, str):
                params[str(key).upper()] = [value]
            elif isinstance(value, (list, tuple)):
                params[str(key).upper()] = [str(item) for item in value]
    types = _normalize_types(entry.get("types", entry.get("type")))
    if types:
        params.setdefault("TYPE", [])
        existing = {item.upper() for item in params["TYPE"]}
        params["TYPE"].extend(item for item in types if item not in existing)
    return params


def _entry_value(entry: object) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in ("value", "email", "phone", "number", "address"):
            if key in entry and entry[key] is not None:
                return str(entry[key])
    return ""


def _iter_records(value: object) -> Iterable[Dict[str, object]]:
    if value is None:
        return []
    if isinstance(value, str):
        return [{"value": value}]
    if isinstance(value, dict):
        if any(key in value for key in ("value", "email", "phone", "number", "address")):
            return [value]
        return [{"value": str(item)} for item in value.values()]
    if isinstance(value, (list, tuple)):
        records: List[Dict[str, object]] = []
        for item in value:
            if isinstance(item, dict):
                records.append(item)
            elif item is not None:
                records.append({"value": str(item)})
        return records
    return [{"value": str(value)}]


def _n_raw_from_object(value: object) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        pieces = value.split(";")
    elif isinstance(value, (list, tuple)):
        pieces = [str(item) for item in value]
    elif isinstance(value, dict):
        pieces = [
            str(value.get(key, ""))
            for key in ("family", "given", "additional", "prefix", "suffix")
        ]
    else:
        return None
    pieces = (pieces + ["", "", "", "", ""])[:5]
    return ";".join(escape_text(piece) for piece in pieces)


def contact_from_dict(data: Dict[str, object]) -> Contact:
    """Build a contact from the JSON representation used by vcf-kit."""
    if not isinstance(data, dict):
        raise ValueError("each JSON contact must be an object")
    version = str(data.get("version", data.get("vcard_version", "3.0")) or "3.0")
    contact = Contact(version=version)

    fn_value = data.get("fn", data.get("full_name", data.get("display_name")))
    if fn_value is not None:
        contact.add_text("FN", fn_value)

    n_value = data.get("n", data.get("name"))
    if isinstance(n_value, str) and fn_value is None and ";" not in n_value:
        # A plain "name" field is more naturally a formatted name than N.
        contact.add_text("FN", n_value)
    else:
        raw_n = _n_raw_from_object(n_value)
        if raw_n is not None:
            contact.add_raw("N", raw_n)

    for key in ("org", "organization", "company"):
        if key in data and data[key] is not None:
            contact.add_text("ORG", data[key])
            break
    for key in ("title", "job_title"):
        if key in data and data[key] is not None:
            contact.add_text("TITLE", data[key])
            break
    for key in ("note", "notes"):
        if key in data and data[key] is not None:
            value = data[key]
            if isinstance(value, (list, tuple)):
                for item in value:
                    contact.add_text("NOTE", item)
            else:
                contact.add_text("NOTE", value)
            break
    for key in ("birthday", "bday", "dob"):
        if key in data and data[key] is not None:
            contact.add_text("BDAY", data[key])
            break
    for key in ("uid", "id"):
        if key in data and data[key] is not None:
            contact.add_text("UID", data[key])
            break

    for entry in _iter_records(data.get("emails", data.get("email"))):
        value = _entry_value(entry)
        if value != "":
            contact.add_text("EMAIL", value, params=_params_for_entry(entry))
    for entry in _iter_records(data.get("phones", data.get("phone", data.get("tel")))):
        value = _entry_value(entry)
        if value != "":
            contact.add_text("TEL", value, params=_params_for_entry(entry))

    urls = data.get("urls", data.get("url", data.get("website")))
    for entry in _iter_records(urls):
        value = _entry_value(entry)
        if value:
            contact.add_text("URL", value, params=_params_for_entry(entry))

    # Make imported data practical for vCard output if FN was omitted.
    if not contact.fn:
        if contact.name:
            contact.add_text("FN", contact.name)
        elif contact.emails:
            contact.add_text("FN", contact.emails[0])
        elif contact.phones:
            contact.add_text("FN", contact.phones[0])

    return contact


def json_to_contacts(text: str) -> List[Contact]:
    """Parse a JSON array (or ``{"contacts": [...]}``) into contacts."""
    payload = json.loads(text)
    if isinstance(payload, dict):
        if "contacts" in payload:
            payload = payload["contacts"]
        elif "vcards" in payload:
            payload = payload["vcards"]
        else:
            payload = [payload]
    if not isinstance(payload, list):
        raise ValueError("JSON input must be a contact object or a list of contacts")
    contacts: List[Contact] = []
    for index, item in enumerate(payload, 1):
        if not isinstance(item, dict):
            raise ValueError(f"contact {index} is not a JSON object")
        contacts.append(contact_from_dict(item))
    return contacts


# ---------------------------------------------------------------------------
# CSV conversion
# ---------------------------------------------------------------------------


CSV_COLUMNS = [
    "fn",
    "n",
    "email",
    "phone",
    "org",
    "title",
    "note",
    "birthday",
    "uid",
]


def contacts_to_csv(contacts: Iterable[Contact]) -> str:
    """Serialize contacts to CSV.

    Multiple e-mail addresses/phone numbers are written ``;``-separated.
    """
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for contact in contacts:
        n_value = ""
        if contact.properties_named("N"):
            n_value = ";".join(contact.n_components)
        note_value = "\n".join(contact.notes)
        writer.writerow(
            [
                contact.fn,
                n_value,
                "; ".join(contact.emails),
                "; ".join(contact.phones),
                contact.org,
                contact.title,
                note_value,
                contact.birthday,
                contact.uid,
            ]
        )
    return output.getvalue()


def _normalized_header(value: str) -> str:
    value = re.sub(r"[\s\-]+", "_", value.strip().lower())
    return value.strip("_")


def _split_multi_cell(value: str) -> List[str]:
    if not value:
        return []
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if ";" in value:
        pieces = re.split(r"\s*;\s*", value)
    elif "|" in value:
        pieces = re.split(r"\s*\|\s*", value)
    elif "\n" in value:
        pieces = value.splitlines()
    elif "," in value and value.count("@") > 1:
        pieces = re.split(r"\s*,\s*", value)
    else:
        pieces = [value]
    return [piece.strip() for piece in pieces if piece.strip()]


def _first(row: Dict[str, str], *names: str) -> str:
    for name in names:
        if name in row and row[name].strip():
            return row[name].strip()
    return ""


def csv_to_contacts(text: str) -> List[Contact]:
    """Parse CSV produced by typical contact exports or by vcf-kit."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV input has no header row")

    contacts: List[Contact] = []
    for raw_row in reader:
        row: Dict[str, str] = {}
        for key, value in raw_row.items():
            if key is None:
                continue
            row[_normalized_header(key)] = value or ""

        # Skip completely empty rows.
        if not any(value.strip() for value in row.values()):
            continue

        contact = Contact(version="3.0")
        full_name = _first(row, "fn", "full_name", "fullname", "display_name", "name")
        first_name = _first(row, "first_name", "firstname", "given_name", "given")
        last_name = _first(row, "last_name", "lastname", "family_name", "family", "surname")
        middle_name = _first(row, "middle_name", "middlename", "additional_name", "additional")
        prefix = _first(row, "prefix", "name_prefix")
        suffix = _first(row, "suffix", "name_suffix")
        n_value = _first(row, "n", "structured_name")

        n_parts: Optional[List[str]] = None
        if n_value:
            n_parts = (n_value.split(";") + ["", "", "", "", ""])[:5]
        elif any((first_name, last_name, middle_name, prefix, suffix)):
            n_parts = [last_name, first_name, middle_name, prefix, suffix]
        if n_parts is not None:
            contact.add_raw("N", ";".join(escape_text(part) for part in n_parts))

        if not full_name:
            full_name = " ".join(
                piece for piece in (prefix, first_name, middle_name, last_name, suffix) if piece
            )
        if full_name:
            contact.add_text("FN", full_name)

        org = _first(row, "org", "organization", "organisation", "company", "employer")
        if org:
            contact.add_text("ORG", org)
        title = _first(row, "title", "job_title", "position")
        if title:
            contact.add_text("TITLE", title)
        note = _first(row, "note", "notes", "comments")
        if note:
            contact.add_text("NOTE", note)
        birthday = _first(row, "birthday", "bday", "birthdate", "dob", "date_of_birth")
        if birthday:
            contact.add_text("BDAY", birthday)
        uid = _first(row, "uid", "id")
        if uid:
            contact.add_text("UID", uid)

        email_values = _split_multi_cell(_first(row, "email", "emails", "e_mail", "email_address"))
        if not email_values:
            # Accept email1/email_2 style columns.
            for key in sorted(row):
                if re.fullmatch(r"e_?mail_?\d+", key):
                    email_values.extend(_split_multi_cell(row[key]))
        email_types = _normalize_types(
            _first(row, "email_type", "email_types", "e_mail_type")
        )
        for index, value in enumerate(email_values):
            types = email_types
            if len(email_types) == len(email_values) and len(email_values) > 1:
                types = [email_types[index]]
            contact.add_text("EMAIL", value, types=types)

        phone_values = _split_multi_cell(
            _first(row, "phone", "phones", "tel", "telephone", "phone_number")
        )
        if not phone_values:
            for key in sorted(row):
                if re.fullmatch(r"(?:phone|tel)_?\d+", key):
                    phone_values.extend(_split_multi_cell(row[key]))
        phone_types = _normalize_types(
            _first(row, "phone_type", "phone_types", "tel_type")
        )
        for index, value in enumerate(phone_values):
            types = phone_types
            if len(phone_types) == len(phone_values) and len(phone_values) > 1:
                types = [phone_types[index]]
            contact.add_text("TEL", value, types=types)

        url_values = _split_multi_cell(_first(row, "url", "urls", "website", "web"))
        for value in url_values:
            contact.add_text("URL", value)

        if not contact.fn:
            if contact.name:
                contact.add_text("FN", contact.name)
            elif contact.emails:
                contact.add_text("FN", contact.emails[0])

        contacts.append(contact)

    return contacts


# ---------------------------------------------------------------------------
# Normalization, search, and summaries
# ---------------------------------------------------------------------------


def normalize_email(value: str) -> str:
    return value.strip().casefold()


def normalize_phone(value: str) -> str:
    return re.sub(r"\D", "", value)


def normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"\s+", " ", value).strip()


def _contact_name_key(contact: Contact) -> str:
    return normalize_name(contact.name)


def _identity_keys(contact: Contact, by: str) -> List[str]:
    keys: List[str] = []
    if by in ("email", "all"):
        keys.extend(f"email:{normalize_email(value)}" for value in contact.emails)
    if by in ("phone", "all"):
        keys.extend(f"phone:{normalize_phone(value)}" for value in contact.phones if normalize_phone(value))
    if by in ("name", "all"):
        name_key = _contact_name_key(contact)
        if name_key:
            keys.append(f"name:{name_key}")
    seen = set()
    unique_keys: List[str] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique_keys.append(key)
    return unique_keys


def search_contacts(
    contacts: Sequence[Contact],
    query: Optional[str] = None,
    org: Optional[str] = None,
    has_email: bool = False,
    has_phone: bool = False,
) -> List[Contact]:
    """Filter contacts by case-insensitive substring and presence flags."""
    query_folded = query.casefold() if query else ""
    org_folded = org.casefold() if org else ""
    matches: List[Contact] = []
    for contact in contacts:
        if query_folded:
            haystack = "\n".join(contact.search_values()).casefold()
            if query_folded not in haystack:
                continue
        if org_folded:
            haystack = "\n".join(contact.orgs).casefold()
            if org_folded not in haystack:
                continue
        if has_email and not contact.emails:
            continue
        if has_phone and not contact.phones:
            continue
        matches.append(contact)
    return matches


def _duplicate_groups(contacts: Sequence[Contact], by: str) -> List[List[Contact]]:
    count = len(contacts)
    parent = list(range(count))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    seen: Dict[str, int] = {}
    for index, contact in enumerate(contacts):
        for key in _identity_keys(contact, by):
            if key in seen:
                union(seen[key], index)
            else:
                seen[key] = index

    groups: Dict[int, List[Contact]] = {}
    for index, contact in enumerate(contacts):
        groups.setdefault(find(index), []).append(contact)
    return list(groups.values())


def _properties_equivalent(left: Property, right: Property) -> bool:
    if left.name.upper() != right.name.upper():
        return False
    if left.name.upper() == "EMAIL":
        return normalize_email(left.decoded()) == normalize_email(right.decoded())
    if left.name.upper() == "TEL":
        return normalize_phone(left.decoded()) == normalize_phone(right.decoded())
    return normalize_name(left.decoded()) == normalize_name(right.decoded())


def _merge_property_params(target: Property, incoming: Property) -> None:
    for key, values in incoming.params.items():
        target.params.setdefault(key, [])
        existing = {item.casefold() for item in target.params[key]}
        for value in values:
            if value.casefold() not in existing:
                target.params[key].append(value)
                existing.add(value.casefold())


def merge_contacts(contacts: Sequence[Contact]) -> Contact:
    """Merge a duplicate group, keeping the first contact as the base."""
    if not contacts:
        raise ValueError("cannot merge an empty list of contacts")
    merged = contacts[0].clone()
    for other in contacts[1:]:
        for prop in other.properties:
            if prop.name.upper() == "VERSION":
                continue
            same_named = merged.properties_named(prop.name)
            equivalent = next(
                (existing for existing in same_named if _properties_equivalent(existing, prop)),
                None,
            )
            if equivalent is not None:
                _merge_property_params(equivalent, prop)
                continue

            if prop.name.upper() in _SINGLE_VALUE_PROPERTIES and same_named:
                # Prefer a non-empty value over an empty one.
                if any(existing.decoded().strip() for existing in same_named):
                    continue
                target = same_named[0]
                target.value = prop.value
                _merge_property_params(target, prop)
                continue

            if prop.name.upper() == "NOTE" and same_named:
                target = same_named[0]
                existing_text = target.decoded().strip()
                incoming_text = prop.decoded().strip()
                if incoming_text and incoming_text not in existing_text.splitlines():
                    target.value = escape_text(
                        existing_text + ("\n" if existing_text else "") + incoming_text
                    )
                continue

            merged.properties.append(prop.clone())
    return merged


@dataclass
class DedupResult:
    contacts: List[Contact] = field(default_factory=list)
    groups: List[List[Contact]] = field(default_factory=list)
    by: str = "all"
    merge_fields: bool = False

    @property
    def duplicate_groups(self) -> List[List[Contact]]:
        return [group for group in self.groups if len(group) > 1]

    @property
    def input_count(self) -> int:
        return sum(len(group) for group in self.groups)

    @property
    def unique_count(self) -> int:
        return len(self.contacts)

    @property
    def duplicate_count(self) -> int:
        return self.input_count - self.unique_count

    def report_dict(self) -> Dict[str, object]:
        groups = []
        for group in self.duplicate_groups:
            groups.append(
                {
                    "count": len(group),
                    "contacts": [
                        {
                            "fn": contact.fn,
                            "emails": contact.emails,
                            "phones": contact.phones,
                            "org": contact.org,
                        }
                        for contact in group
                    ],
                }
            )
        return {
            "input_contacts": self.input_count,
            "unique_contacts": self.unique_count,
            "duplicates_removed": self.duplicate_count,
            "by": self.by,
            "merge_fields": self.merge_fields,
            "groups": groups,
        }


def deduplicate(
    contacts: Sequence[Contact], by: str = "all", merge_fields: bool = False
) -> DedupResult:
    """Group duplicate contacts and return one contact per group.

    ``by='all'`` matches contacts sharing *any* normalized e-mail, phone, or
    name value.  Groups are transitive.
    """
    if by not in ("email", "phone", "name", "all"):
        raise ValueError("by must be one of: email, phone, name, all")
    groups = _duplicate_groups(contacts, by)
    output: List[Contact] = []
    for group in groups:
        if merge_fields and len(group) > 1:
            output.append(merge_contacts(group))
        else:
            output.append(group[0].clone())
    return DedupResult(contacts=output, groups=groups, by=by, merge_fields=merge_fields)


def deduplicate_contacts(
    contacts: Sequence[Contact], by: str = "all", merge_fields: bool = False
) -> DedupResult:
    """Alias for :func:`deduplicate`."""
    return deduplicate(contacts, by=by, merge_fields=merge_fields)


def summarize(contacts: Sequence[Contact]) -> Dict[str, int]:
    """Return aggregate counts used by ``vcf-kit summary``."""
    result = deduplicate(contacts, by="all", merge_fields=False)
    return {
        "contacts": len(contacts),
        "with_email": sum(1 for contact in contacts if contact.emails),
        "with_phone": sum(1 for contact in contacts if contact.phones),
        "with_org": sum(1 for contact in contacts if contact.org),
        "with_birthday": sum(1 for contact in contacts if contact.birthday),
        "duplicates": result.duplicate_count,
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@dataclass
class ValidationIssue:
    source: str
    line_number: Optional[int]
    message: str
    contact_index: Optional[int] = None

    def format(self) -> str:
        location = self.source or "<input>"
        if self.line_number:
            location = f"{location}:{self.line_number}"
        if self.contact_index is not None:
            return f"{location}: contact {self.contact_index}: {self.message}"
        return f"{location}: {self.message}"

    def as_dict(self) -> Dict[str, object]:
        return {
            "source": self.source,
            "line": self.line_number,
            "contact": self.contact_index,
            "message": self.message,
        }


def validate_contacts(
    contacts: Sequence[Contact],
    parse_issues: Iterable[ParseIssue] = (),
    source: str = "<input>",
) -> List[ValidationIssue]:
    """Return all validation errors, including parser issues."""
    issues: List[ValidationIssue] = []
    for issue in parse_issues:
        if issue.severity == "error":
            issues.append(
                ValidationIssue(
                    source=issue.source or source,
                    line_number=issue.line_number or None,
                    message=issue.message,
                )
            )

    for index, contact in enumerate(contacts, 1):
        contact_source = contact.source or source
        if not contact.fn:
            issues.append(
                ValidationIssue(
                    source=contact_source,
                    line_number=contact.line_number or None,
                    message="missing FN",
                    contact_index=index,
                )
            )
        for prop in contact.properties_named("EMAIL"):
            value = prop.decoded().strip()
            if not value:
                issues.append(
                    ValidationIssue(
                        source=contact_source,
                        line_number=prop.line_number or contact.line_number or None,
                        message="empty EMAIL value",
                        contact_index=index,
                    )
                )
            elif not _EMAIL_RE.match(value):
                issues.append(
                    ValidationIssue(
                        source=contact_source,
                        line_number=prop.line_number or contact.line_number or None,
                        message=f"malformed email: {value}",
                        contact_index=index,
                    )
                )
        for prop in contact.properties_named("TEL"):
            if not prop.decoded().strip():
                issues.append(
                    ValidationIssue(
                        source=contact_source,
                        line_number=prop.line_number or contact.line_number or None,
                        message="empty phone value",
                        contact_index=index,
                    )
                )
    return issues


# ---------------------------------------------------------------------------
# Presentation helper
# ---------------------------------------------------------------------------


def format_table(contacts: Sequence[Contact]) -> str:
    """Format contacts as a simple fixed-width table."""
    headers = ["FN", "EMAIL", "PHONE", "ORG"]
    rows = [
        [
            contact.display_name,
            ", ".join(contact.emails),
            ", ".join(contact.phones),
            contact.org,
        ]
        for contact in contacts
    ]
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = [
        "  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)),
        "  ".join("-" * width for width in widths),
    ]
    for row in rows:
        lines.append(
            "  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)).rstrip()
        )
    return "\n".join(lines) + "\n"
