# vcf-kit

A complete, zero-dependency Python 3.9+ command-line utility for vCard (`.vcf`)
contact files. Parse vCard 3.0 and 4.0 files, search contacts, estimate and
remove duplicates, validate data, and convert between `.vcf`, `.csv`, and
`.json`.

## Features

- RFC-compliant line unfolding (continuation lines beginning with a space or tab)
- Property parameters such as `TEL;TYPE=CELL` and `EMAIL;TYPE=WORK,INTERNET`
- Escaped values (`\,`, `\;`, `\n`, `\\`)
- Multiple `BEGIN:VCARD` / `END:VCARD` blocks per file, CRLF or LF
- Grouped properties (`item1.EMAIL:...`)
- Summary counts and a duplicate estimate
- Case-insensitive search across names, e-mail, phone, organization, and notes
- Table, JSON, CSV, or vCard search output
- Duplicate detection by normalized e-mail, phone digits, name, or all three
- Optional field merging from duplicate records
- Bidirectional conversion:
  - vCard to JSON or CSV
  - JSON or CSV to vCard 3.0
- Validation with a non-zero exit status on errors
- Standard library only

## Project layout

```text
vcf-kit/
├── pyproject.toml
├── vcf_kit/
│   ├── __init__.py
│   ├── core.py
│   └── cli.py
├── tests/
│   └── test_vcf_kit.py
├── README.md
├── LICENSE
└── .gitignore
```

## Quick start

Run directly from the project directory without installing anything:

```bash
PYTHONPATH=. python3 -m vcf_kit.cli --help
PYTHONPATH=. python3 -m vcf_kit.cli summary contacts.vcf
```

To install the `vcf-kit` console command in a virtual environment:

```bash
python3 -m pip install .
vcf-kit --help
```

The package itself has no runtime dependencies.

## Commands

### summary

```bash
vcf-kit summary contacts.vcf
vcf-kit summary contacts.vcf --json
```

The text report includes total contacts, contacts with e-mail, phone,
organization, and birthday, plus an estimated number of duplicate contacts. The
estimate uses the same normalized identity matching as `dedup --by all`.

### search

```bash
vcf-kit search contacts.vcf --query alice
vcf-kit search contacts.vcf --org acme --has-email
vcf-kit search contacts.vcf --has-phone --format json
vcf-kit search contacts.vcf --query smith --format csv -o matches.csv
vcf-kit search contacts.vcf --query smith --format vcf -o matches.vcf
```

`--query` performs a case-insensitive substring search across `FN`, `N`,
`EMAIL`, `TEL`, `ORG`, and `NOTE`. `--org` is a case-insensitive organization
substring filter. `--has-email` and `--has-phone` require at least one non-empty
value.

Output format is `table` by default. It can be selected explicitly with
`--format table|json|csv|vcf` or inferred from the `--output` suffix
(`.json`, `.csv`, `.vcf`).

### dedup

```bash
vcf-kit dedup contacts.vcf --by email --merge-fields -o clean.vcf
vcf-kit dedup contacts.vcf --by phone --report
vcf-kit dedup contacts.vcf --by all --format json -o dedup-report.json
```

Matching keys are normalized before comparison:

- `email`: trimmed, lower-cased e-mail
- `phone`: digits only (formatting and punctuation ignored)
- `name`: Unicode-normalized, lower-cased, whitespace-collapsed name
- `all` (default): union of all available e-mail, phone, and name keys

With `--by all`, contacts match if they share *any* normalized identifier, and
groups are transitive. Without `--merge-fields`, the first contact in each
duplicate group is kept unchanged. With `--merge-fields`, missing fields are
filled from later contacts; unique e-mails, phones, URLs, and other properties
are added; matching properties have their types combined; notes are appended.

Default output is a clean vCard stream. `--report` produces a text summary, and
`--format json` produces a machine-readable report. A `.txt`, `.report`, or
`.md` output path implies a text report; `.json` implies a JSON report; `.vcf`
implies vCards.

### convert

```bash
# vCard -> JSON
vcf-kit convert contacts.vcf --to json -o contacts.json

# vCard -> CSV
vcf-kit convert contacts.vcf -o contacts.csv

# JSON -> vCard 3.0
vcf-kit convert contacts.json --to vcf -o contacts.vcf

# CSV -> vCard 3.0
vcf-kit convert contacts.csv contacts.vcf

# Write to stdout
vcf-kit convert contacts.vcf --to json
```

Input format is inferred from the file extension or content. Output format is
selected by `--to` (also available as `--format`) or inferred from the output
file suffix. If neither is provided, vCard input defaults to JSON output, and
CSV/JSON input defaults to vCard output.

Reverse conversions always write vCard **3.0**.

CSV files use these columns:

```text
fn,n,email,phone,org,title,note,birthday,uid
```

Multiple e-mail addresses and phone numbers are separated with `;`. The CSV
reader is more permissive and recognizes common aliases such as `full_name`,
`first_name`, `last_name`, `emails`, `telephone`, `organization`, `company`,
`job_title`, `dob`, and `website`, plus `email1`, `phone1`, etc.

JSON output is an array of objects. Multiple e-mail/phone values retain their
types:

```json
[
  {
    "fn": "Alice Smith",
    "n": {
      "family": "Smith",
      "given": "Alice",
      "additional": "",
      "prefix": "",
      "suffix": ""
    },
    "emails": [
      {
        "value": "alice@example.com",
        "types": ["WORK"]
      }
    ],
    "phones": [
      {
        "value": "+1 555 123 4567",
        "types": ["CELL"]
      }
    ],
    "org": "Acme, Inc.",
    "title": "Engineer",
    "note": "Met at conference",
    "birthday": "1990-04-01",
    "uid": "alice-1",
    "version": "3.0"
  }
]
```

The JSON reader also accepts a single contact object, a `{"contacts": [...]}`
wrapper, plain string values for e-mail/phone arrays, a top-level `name`
object, and aliases such as `organization`, `job_title`, `bday`, and `url`.

### validate

```bash
vcf-kit validate contacts.vcf
vcf-kit validate contacts.vcf --json
```

Validation reports:

- missing or empty `FN`
- malformed e-mail addresses
- empty `TEL` values
- unclosed `BEGIN:VCARD` blocks
- malformed content lines and unmatched `BEGIN` / `END` markers

The command exits with status `1` if any error is found and `0` otherwise.
Missing files or unreadable input exit with status `2`.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success / validation passed |
| 1 | Validation errors found |
| 2 | CLI usage, conversion, or I/O error |

## Library use

The core module is importable and has no CLI dependencies:

```python
from vcf_kit.core import parse_vcf, search_contacts, serialize_vcf

contacts = parse_vcf(open("contacts.vcf", encoding="utf-8").read())
matches = search_contacts(contacts, query="alice", has_email=True)
print(serialize_vcf(matches))
```

Useful core functions include `parse_vcf_detailed` (contacts and parse issues),
`summarize`, `deduplicate`, `merge_contacts`, `validate_contacts`,
`contacts_to_json`, `json_to_contacts`, `contacts_to_csv`, and
`csv_to_contacts`.

## Tests

The test suite uses only `unittest`:

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT. See [LICENSE](LICENSE).
