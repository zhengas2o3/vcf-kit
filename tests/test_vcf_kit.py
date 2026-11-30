"""Comprehensive unittest suite for vcf-kit."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from vcf_kit.cli import main
from vcf_kit.core import (
    Contact,
    contacts_to_csv,
    contacts_to_json,
    csv_to_contacts,
    deduplicate,
    escape_text,
    json_to_contacts,
    merge_contacts,
    normalize_email,
    normalize_name,
    normalize_phone,
    parse_vcf,
    parse_vcf_detailed,
    search_contacts,
    serialize_vcf,
    summarize,
    unescape_text,
    validate_contacts,
)


ALICE = """\
BEGIN:VCARD
VERSION:3.0
FN:Alice Smith
N:Smith;Alice;;;
EMAIL;TYPE=WORK:alice@example.com
TEL;TYPE=CELL:+1 (555) 123-4567
ORG:Acme, Inc.
TITLE:Engineer
NOTE:Met at conference
BDAY:1990-04-01
UID:alice-1
END:VCARD
"""

BOB = """\
BEGIN:VCARD
VERSION:4.0
FN:Bob Jones
N:Jones;Bob;;;
EMAIL;TYPE=HOME:bob@example.com
TEL;TYPE=VOICE:(555) 987-6543
ORG:Beta Corp
END:VCARD
"""


def run_cli(*args):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(list(args))
    return code, stdout.getvalue(), stderr.getvalue()


def core_fields(contact):
    return (
        contact.fn,
        tuple(contact.emails),
        tuple(contact.phones),
        contact.org,
        contact.title,
        contact.note,
        contact.birthday,
        contact.uid,
    )


class ParserTests(unittest.TestCase):
    def test_multiple_cards(self):
        contacts = parse_vcf(ALICE + BOB)
        self.assertEqual(len(contacts), 2)
        self.assertEqual(contacts[0].fn, "Alice Smith")
        self.assertEqual(contacts[1].fn, "Bob Jones")
        self.assertEqual(contacts[0].version, "3.0")
        self.assertEqual(contacts[1].version, "4.0")

    def test_rfc_line_folding(self):
        text = (
            "BEGIN:VCARD\r\n"
            "VERSION:3.0\r\n"
            "FN:Alice \r\n"
            " Smith\r\n"
            "N:Smith;Alice;;;\r\n"
            "NOTE:A long note that is folded\r\n"
            "\t onto a second physical line.\r\n"
            "END:VCARD\r\n"
        )
        contacts = parse_vcf(text)
        self.assertEqual(contacts[0].fn, "Alice Smith")
        self.assertEqual(
            contacts[0].note,
            "A long note that is folded onto a second physical line.",
        )

    def test_property_parameters_and_types(self):
        text = (
            "BEGIN:VCARD\n"
            "VERSION:3.0\n"
            "FN:Type Test\n"
            "EMAIL;TYPE=WORK,INTERNET;PREF=1:test@example.com\n"
            "TEL;TYPE=CELL;TYPE=VOICE:+1 555 000 1111\n"
            "item1.URL;TYPE=HOME:https://example.com\n"
            "END:VCARD\n"
        )
        contact = parse_vcf(text)[0]
        email = contact.properties_named("EMAIL")[0]
        phone = contact.properties_named("TEL")[0]
        url = contact.properties_named("URL")[0]
        self.assertEqual(email.types(), ["WORK", "INTERNET"])
        self.assertEqual(email.params["PREF"], ["1"])
        self.assertEqual(phone.types(), ["CELL", "VOICE"])
        self.assertEqual(url.group, "item1")
        self.assertEqual(url.decoded(), "https://example.com")

    def test_escaped_values_and_round_trip(self):
        text = (
            "BEGIN:VCARD\n"
            "VERSION:3.0\n"
            "FN:O\\;Connor, Jane\n"
            "N:O\\;Connor;Jane;;;\n"
            "NOTE:Line one\\nLine two\\, with comma\\; semicolon\\\\slash\n"
            "END:VCARD\n"
        )
        contact = parse_vcf(text)[0]
        self.assertEqual(contact.fn, "O;Connor, Jane")
        self.assertEqual(contact.n_components[0], "O;Connor")
        self.assertEqual(
            contact.note,
            "Line one\nLine two, with comma; semicolon\\slash",
        )

        reparsed = parse_vcf(serialize_vcf([contact]))[0]
        self.assertEqual(reparsed.fn, contact.fn)
        self.assertEqual(reparsed.n_components, contact.n_components)
        self.assertEqual(reparsed.note, contact.note)

    def test_escape_helpers(self):
        original = "A, B; C\\D\nE"
        encoded = escape_text(original)
        self.assertIn("\\n", encoded)
        self.assertIn("\\,", encoded)
        self.assertIn("\\;", encoded)
        self.assertEqual(unescape_text(encoded), original)

    def test_unclosed_block_is_reported_but_contact_is_kept(self):
        result = parse_vcf_detailed(
            "BEGIN:VCARD\nVERSION:3.0\nFN:Broken\n", source="broken.vcf"
        )
        self.assertEqual(len(result.contacts), 1)
        self.assertEqual(result.contacts[0].fn, "Broken")
        self.assertTrue(any("unclosed VCARD block" in issue.message for issue in result.issues))
        self.assertEqual(result.issues[0].source, "broken.vcf")

    def test_blank_lines_and_crlf(self):
        contacts = parse_vcf("\r\n\r\n" + ALICE.replace("\n", "\r\n") + "\r\n\r\n")
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0].emails, ["alice@example.com"])

    def test_utf8_bom(self):
        contacts = parse_vcf("﻿" + ALICE)
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0].fn, "Alice Smith")


class SummaryAndSearchTests(unittest.TestCase):
    def setUp(self):
        duplicate_alice = ALICE.replace("UID:alice-1", "UID:alice-2")
        self.contacts = parse_vcf(ALICE + BOB + duplicate_alice)

    def test_summary(self):
        stats = summarize(self.contacts)
        self.assertEqual(stats["contacts"], 3)
        self.assertEqual(stats["with_email"], 3)
        self.assertEqual(stats["with_phone"], 3)
        self.assertEqual(stats["with_org"], 3)
        self.assertEqual(stats["with_birthday"], 2)
        self.assertEqual(stats["duplicates"], 1)

    def test_search_query_is_case_insensitive_across_fields(self):
        self.assertEqual([c.fn for c in search_contacts(self.contacts, query="ALICE")], ["Alice Smith", "Alice Smith"])
        self.assertEqual([c.fn for c in search_contacts(self.contacts, query="beta")], ["Bob Jones"])
        self.assertEqual([c.fn for c in search_contacts(self.contacts, query="conference")], ["Alice Smith", "Alice Smith"])
        self.assertEqual(search_contacts(self.contacts, query="nobody"), [])

    def test_search_org_and_presence_filters(self):
        self.assertEqual(
            [c.fn for c in search_contacts(self.contacts, org="acme")],
            ["Alice Smith", "Alice Smith"],
        )
        no_phone = Contact()
        no_phone.add_text("FN", "No Phone")
        no_phone.add_text("EMAIL", "nophone@example.com")
        with_phone = search_contacts(
            self.contacts + [no_phone], has_email=True, has_phone=True
        )
        self.assertNotIn("No Phone", [c.fn for c in with_phone])
        only_phone = search_contacts(
            self.contacts + [no_phone], has_phone=True
        )
        self.assertNotIn("No Phone", [c.fn for c in only_phone])
        self.assertEqual(len(only_phone), 3)

    def test_search_no_filters_returns_all(self):
        self.assertEqual(len(search_contacts(self.contacts)), 3)


class DedupTests(unittest.TestCase):
    def test_normalizers(self):
        self.assertEqual(normalize_email(" Alice@Example.COM "), "alice@example.com")
        self.assertEqual(normalize_phone("+1 (555) 123-4567"), "15551234567")
        self.assertEqual(normalize_name("  Alice   SMITH "), "alice smith")

    def test_dedup_by_email_normalization(self):
        first = Contact()
        first.add_text("FN", "Alice")
        first.add_text("EMAIL", "ALICE@EXAMPLE.COM")
        second = Contact()
        second.add_text("FN", "Alice Duplicate")
        second.add_text("EMAIL", " alice@example.com ")
        result = deduplicate([first, second], by="email")
        self.assertEqual(result.unique_count, 1)
        self.assertEqual(result.duplicate_count, 1)
        self.assertEqual(result.contacts[0].fn, "Alice")

    def test_dedup_by_phone_and_name(self):
        first = Contact()
        first.add_text("FN", "Alice Smith")
        first.add_text("TEL", "+1 (555) 123-4567")
        second = Contact()
        second.add_text("FN", "A. Smith")
        second.add_text("TEL", "15551234567")
        self.assertEqual(deduplicate([first, second], by="phone").unique_count, 1)

        third = Contact()
        third.add_text("FN", "  alice   smith ")
        fourth = Contact()
        fourth.add_text("FN", "ALICE SMITH")
        self.assertEqual(deduplicate([third, fourth], by="name").unique_count, 1)

    def test_dedup_all_is_transitive(self):
        first = Contact()
        first.add_text("FN", "One")
        first.add_text("EMAIL", "shared@example.com")
        first.add_text("TEL", "111")
        second = Contact()
        second.add_text("FN", "Two")
        second.add_text("EMAIL", "shared@example.com")
        second.add_text("TEL", "222")
        third = Contact()
        third.add_text("FN", "Three")
        third.add_text("EMAIL", "other@example.com")
        third.add_text("TEL", "222")
        result = deduplicate([first, second, third], by="all")
        self.assertEqual(result.unique_count, 1)
        self.assertEqual(result.duplicate_count, 2)
        self.assertEqual(len(result.duplicate_groups), 1)

    def test_merge_fields_from_duplicates(self):
        first = Contact()
        first.version = "3.0"
        first.add_text("FN", "Alice Smith")
        first.add_text("EMAIL", "alice@work.example", types=["WORK"])
        first.add_text("TEL", "+1 (555) 123-4567")
        first.add_text("NOTE", "First note")

        second = Contact()
        second.version = "3.0"
        second.add_text("FN", "Alice S.")
        second.add_text("EMAIL", "alice@home.example", types=["HOME"])
        second.add_text("EMAIL", "ALICE@WORK.EXAMPLE", types=["INTERNET"])
        second.add_text("TEL", "15551234567")
        second.add_text("ORG", "Acme")
        second.add_text("TITLE", "Engineer")
        second.add_text("NOTE", "Second note")
        second.add_text("BDAY", "1990-01-01")

        merged = merge_contacts([first, second])
        self.assertEqual(merged.fn, "Alice Smith")
        self.assertEqual(merged.emails, ["alice@work.example", "alice@home.example"])
        self.assertEqual(len(merged.phones), 1)
        self.assertEqual(merged.org, "Acme")
        self.assertEqual(merged.title, "Engineer")
        self.assertEqual(merged.birthday, "1990-01-01")
        self.assertIn("First note", merged.note)
        self.assertIn("Second note", merged.note)
        work_email = merged.properties_named("EMAIL")[0]
        self.assertEqual(set(work_email.types()), {"WORK", "INTERNET"})

    def test_dedup_without_merge_keeps_first(self):
        first = Contact()
        first.add_text("FN", "Alice")
        first.add_text("EMAIL", "alice@example.com")
        second = Contact()
        second.add_text("FN", "Alice")
        second.add_text("EMAIL", "alice@example.com")
        second.add_text("ORG", "Acme")
        result = deduplicate([first, second], by="email", merge_fields=False)
        self.assertEqual(len(result.contacts), 1)
        self.assertEqual(result.contacts[0].org, "")


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.contacts = parse_vcf(ALICE + BOB)

    def test_json_round_trip(self):
        data = json.loads(contacts_to_json(self.contacts))
        self.assertEqual(data[0]["fn"], "Alice Smith")
        self.assertEqual(data[0]["emails"][0]["value"], "alice@example.com")
        self.assertEqual(data[0]["emails"][0]["types"], ["WORK"])
        self.assertEqual(data[0]["phones"][0]["types"], ["CELL"])

        imported = json_to_contacts(contacts_to_json(self.contacts))
        self.assertEqual([core_fields(c) for c in imported], [core_fields(c) for c in self.contacts])
        reparsed = parse_vcf(serialize_vcf(imported, version="3.0"))
        self.assertEqual(reparsed[0].emails, ["alice@example.com"])
        self.assertEqual(reparsed[0].phones, ["+1 (555) 123-4567"])
        self.assertEqual(reparsed[0].org, "Acme, Inc.")
        self.assertEqual(reparsed[0].version, "3.0")

    def test_json_accepts_plain_arrays_and_edit_friendly_keys(self):
        contacts = json_to_contacts(
            json.dumps(
                [
                    {
                        "full_name": "Jane Doe",
                        "email": "jane@example.com",
                        "phone": "+1 555 111 2222",
                        "organization": "Example Co",
                        "job_title": "CTO",
                    }
                ]
            )
        )
        self.assertEqual(contacts[0].fn, "Jane Doe")
        self.assertEqual(contacts[0].emails, ["jane@example.com"])
        self.assertEqual(contacts[0].phones, ["+1 555 111 2222"])
        self.assertEqual(contacts[0].org, "Example Co")
        self.assertEqual(contacts[0].title, "CTO")

    def test_csv_round_trip(self):
        csv_text = contacts_to_csv(self.contacts)
        self.assertTrue(csv_text.startswith("fn,n,email,phone,org,title,note,birthday,uid\n"))
        imported = csv_to_contacts(csv_text)
        self.assertEqual(len(imported), 2)
        self.assertEqual(imported[0].fn, "Alice Smith")
        self.assertEqual(imported[0].emails, ["alice@example.com"])
        self.assertEqual(imported[0].phones, ["+1 (555) 123-4567"])
        self.assertEqual(imported[0].n_components[:2], ["Smith", "Alice"])
        self.assertEqual(imported[0].note, "Met at conference")
        self.assertEqual(imported[0].birthday, "1990-04-01")

        vcf_text = serialize_vcf(imported, version="3.0")
        reparsed = parse_vcf(vcf_text)
        self.assertEqual(reparsed[0].fn, "Alice Smith")
        self.assertEqual(reparsed[0].org, "Acme, Inc.")
        self.assertEqual(reparsed[1].emails, ["bob@example.com"])
        self.assertTrue(all(c.version == "3.0" for c in reparsed))

    def test_csv_import_aliases_and_multiple_values(self):
        text = (
            "full_name,first_name,last_name,email,phone,organization,website\n"
            "Ada Lovelace,Ada,Lovelace,ada@example.com;ada@calc.example,"
            "+44 20 0000 1111,Analytical Engines,https://example.com\n"
        )
        contacts = csv_to_contacts(text)
        self.assertEqual(contacts[0].fn, "Ada Lovelace")
        self.assertEqual(contacts[0].n_components[:2], ["Lovelace", "Ada"])
        self.assertEqual(contacts[0].emails, ["ada@example.com", "ada@calc.example"])
        self.assertEqual(contacts[0].org, "Analytical Engines")
        self.assertEqual(contacts[0].properties_named("URL")[0].decoded(), "https://example.com")


class ValidationTests(unittest.TestCase):
    def test_valid_contacts(self):
        issues = validate_contacts(parse_vcf(ALICE + BOB))
        self.assertEqual(issues, [])

    def test_missing_fn_bad_email_and_empty_phone(self):
        text = (
            "BEGIN:VCARD\n"
            "VERSION:3.0\n"
            "FN:\n"
            "EMAIL:not-an-email\n"
            "TEL:\n"
            "END:VCARD\n"
        )
        contacts = parse_vcf(text)
        issues = validate_contacts(contacts)
        messages = [issue.message for issue in issues]
        self.assertTrue(any("missing FN" in message for message in messages))
        self.assertTrue(any("malformed email" in message for message in messages))
        self.assertTrue(any("empty phone" in message for message in messages))
        self.assertEqual(len(issues), 3)

    def test_unclosed_block_is_a_validation_error(self):
        result = parse_vcf_detailed(
            "BEGIN:VCARD\nVERSION:3.0\nFN:Broken\n", source="broken.vcf"
        )
        issues = validate_contacts(result.contacts, result.issues, source="broken.vcf")
        self.assertTrue(any("unclosed VCARD block" in issue.message for issue in issues))
        self.assertTrue(any(issue.source == "broken.vcf" for issue in issues))

    def test_malformed_content_line_is_reported(self):
        result = parse_vcf_detailed(
            "BEGIN:VCARD\nVERSION:3.0\nFN:Test\nGARBAGE\nEND:VCARD\n"
        )
        self.assertTrue(result.issues)
        self.assertIn("missing ':'", result.issues[0].message)


class CLITests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.vcf = self.root / "contacts.vcf"
        self.vcf.write_text(ALICE + BOB, encoding="utf-8")

    def tearDown(self):
        self.tempdir.cleanup()

    def test_summary_json(self):
        code, stdout, stderr = run_cli("summary", str(self.vcf), "--json")
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        stats = json.loads(stdout)
        self.assertEqual(stats["contacts"], 2)
        self.assertEqual(stats["with_email"], 2)
        self.assertEqual(stats["with_phone"], 2)
        self.assertEqual(stats["with_org"], 2)
        self.assertEqual(stats["with_birthday"], 1)
        self.assertEqual(stats["duplicates"], 0)

    def test_summary_text(self):
        code, stdout, _ = run_cli("summary", str(self.vcf))
        self.assertEqual(code, 0)
        self.assertIn("Contacts: 2", stdout)
        self.assertIn("Contacts with email: 2", stdout)
        self.assertIn("Estimated duplicates: 0", stdout)

    def test_search_json_and_table(self):
        code, stdout, _ = run_cli(
            "search", str(self.vcf), "--query", "alice", "--format", "json"
        )
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["fn"], "Alice Smith")

        code, stdout, _ = run_cli("search", str(self.vcf), "--org", "beta")
        self.assertEqual(code, 0)
        self.assertIn("Bob Jones", stdout)
        self.assertNotIn("Alice Smith", stdout)

    def test_search_vcf_output(self):
        code, stdout, _ = run_cli("search", str(self.vcf), "--query", "bob", "-o", "-", "--format", "vcf")
        self.assertEqual(code, 0)
        contacts = parse_vcf(stdout)
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0].fn, "Bob Jones")

    def test_search_output_inferred_from_suffix(self):
        output = self.root / "found.csv"
        code, stdout, _ = run_cli("search", str(self.vcf), "--query", "alice", "-o", str(output))
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        rows = csv_to_contacts(output.read_text(encoding="utf-8"))
        self.assertEqual(rows[0].fn, "Alice Smith")

    def test_dedup_with_merge_and_output_file(self):
        duplicate = ALICE.replace("UID:alice-1", "UID:alice-2").replace(
            "NOTE:Met at conference", "NOTE:Follow-up note"
        )
        source = self.root / "dupes.vcf"
        source.write_text(ALICE + BOB + duplicate, encoding="utf-8")
        output = self.root / "clean.vcf"
        code, stdout, stderr = run_cli(
            "dedup",
            str(source),
            "--by",
            "email",
            "--merge-fields",
            "-o",
            str(output),
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout, "")
        contacts = parse_vcf(output.read_text(encoding="utf-8"))
        self.assertEqual(len(contacts), 2)
        alice = contacts[0]
        self.assertEqual(len(alice.emails), 1)
        self.assertIn("Met at conference", alice.note)
        self.assertIn("Follow-up note", alice.note)

    def test_dedup_report(self):
        duplicate = ALICE.replace("UID:alice-1", "UID:alice-2")
        source = self.root / "dupes.vcf"
        source.write_text(ALICE + BOB + duplicate, encoding="utf-8")
        code, stdout, _ = run_cli("dedup", str(source), "--by", "email", "--report")
        self.assertEqual(code, 0)
        self.assertIn("Deduplication report", stdout)
        self.assertIn("Input contacts: 3", stdout)
        self.assertIn("Unique contacts: 2", stdout)
        self.assertIn("Duplicates removed: 1", stdout)

    def test_dedup_json_report(self):
        duplicate = ALICE.replace("UID:alice-1", "UID:alice-2")
        source = self.root / "dupes.vcf"
        source.write_text(ALICE + BOB + duplicate, encoding="utf-8")
        code, stdout, _ = run_cli(
            "dedup", str(source), "--by", "email", "--format", "json"
        )
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertEqual(report["duplicates_removed"], 1)
        self.assertEqual(len(report["groups"]), 1)

    def test_convert_vcf_to_json_and_back(self):
        json_file = self.root / "contacts.json"
        code, stdout, _ = run_cli(
            "convert", str(self.vcf), "-o", str(json_file), "--to", "json"
        )
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        payload = json.loads(json_file.read_text(encoding="utf-8"))
        self.assertEqual(payload[0]["fn"], "Alice Smith")

        vcf_file = self.root / "roundtrip.vcf"
        code, stdout, _ = run_cli(
            "convert", str(json_file), str(vcf_file), "--to", "vcf"
        )
        self.assertEqual(code, 0)
        roundtrip = parse_vcf(vcf_file.read_text(encoding="utf-8"))
        self.assertEqual(len(roundtrip), 2)
        self.assertEqual(roundtrip[0].emails, ["alice@example.com"])
        self.assertTrue(all(c.version == "3.0" for c in roundtrip))

    def test_convert_vcf_to_csv_and_csv_to_vcf(self):
        csv_file = self.root / "contacts.csv"
        code, _, _ = run_cli("convert", str(self.vcf), "-o", str(csv_file), "--to", "csv")
        self.assertEqual(code, 0)
        self.assertIn("fn,n,email,phone", csv_file.read_text(encoding="utf-8"))

        back = self.root / "from_csv.vcf"
        code, _, _ = run_cli("convert", str(csv_file), "-o", str(back))
        self.assertEqual(code, 0)
        contacts = parse_vcf(back.read_text(encoding="utf-8"))
        self.assertEqual(contacts[0].fn, "Alice Smith")
        self.assertEqual(contacts[0].org, "Acme, Inc.")
        self.assertEqual(contacts[0].version, "3.0")

    def test_convert_defaults_to_stdout(self):
        code, stdout, _ = run_cli("convert", str(self.vcf))
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(len(payload), 2)

    def test_convert_rejects_unsupported_direction(self):
        json_file = self.root / "contacts.json"
        json_file.write_text("[{\"fn\": \"A\", \"email\": \"a@example.com\"}]", encoding="utf-8")
        code, stdout, stderr = run_cli("convert", str(json_file), "--to", "csv")
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("unsupported conversion", stderr)

    def test_validate_exit_codes(self):
        code, stdout, _ = run_cli("validate", str(self.vcf))
        self.assertEqual(code, 0)
        self.assertIn("OK:", stdout)

        invalid = self.root / "invalid.vcf"
        invalid.write_text(
            "BEGIN:VCARD\nVERSION:3.0\nEMAIL:bad\nTEL:\nEND:VCARD\n",
            encoding="utf-8",
        )
        code, stdout, _ = run_cli("validate", str(invalid))
        self.assertEqual(code, 1)
        self.assertIn("missing FN", stdout)
        self.assertIn("malformed email", stdout)
        self.assertIn("empty phone", stdout)

    def test_validate_detects_unclosed_block(self):
        invalid = self.root / "unclosed.vcf"
        invalid.write_text("BEGIN:VCARD\nVERSION:3.0\nFN:Broken\n", encoding="utf-8")
        code, stdout, _ = run_cli("validate", str(invalid))
        self.assertEqual(code, 1)
        self.assertIn("unclosed VCARD block", stdout)

    def test_validate_json(self):
        invalid = self.root / "invalid.vcf"
        invalid.write_text(
            "BEGIN:VCARD\nVERSION:3.0\nFN:Bad Email\nEMAIL:nope\nEND:VCARD\n",
            encoding="utf-8",
        )
        code, stdout, _ = run_cli("validate", str(invalid), "--json")
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertFalse(payload["valid"])
        self.assertEqual(payload["contacts"], 1)
        self.assertTrue(payload["errors"])

    def test_missing_file_returns_error(self):
        code, stdout, stderr = run_cli("summary", str(self.root / "missing.vcf"))
        self.assertEqual(code, 2)
        self.assertIn("error:", stderr)

    def test_stdin_input(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        old_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO(ALICE)
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = main(["summary", "-", "--json"])
        finally:
            sys.stdin = old_stdin
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["contacts"], 1)


if __name__ == "__main__":
    unittest.main()
