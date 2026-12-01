import json
import tempfile
import unittest
from pathlib import Path

from narwhal.contracts import (
    CONTRACTS,
    JOURNAL,
    ContractVersionError,
    current,
    manifest,
    read_json,
    read_jsonl,
    validate_any_document,
    validate_document,
    versioned,
)


class ContractTests(unittest.TestCase):
    def test_all_current_contracts_round_trip_and_reject_other_versions(self):
        for name in CONTRACTS:
            doc = versioned(name, {"value": 1})
            self.assertEqual(validate_document(doc, name), current(name))
            invalid = (True, -1, 0, current(name) + 1)
            older = CONTRACTS[name].older
            if current(name) > 1 and current(name) - 1 not in older:
                invalid += (current(name) - 1,)
            for value in invalid:
                with self.subTest(name=name, value=value), self.assertRaises(ContractVersionError):
                    validate_document({**doc, "schema_version": value}, name)
            for value in older:
                with self.subTest(name=name, older=value):
                    self.assertEqual(
                        validate_document({**doc, "schema_version": value}, name), value
                    )
        self.assertEqual(set(manifest()["contracts"]), set(CONTRACTS))

    def test_writer_owns_schema_fields(self):
        for field in ("schema", "schema_version"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                versioned(JOURNAL, {field: 1})
        with self.assertRaisesRegex(
            ValueError, r"^journal body cannot replace schema, schema_version$"
        ):
            versioned(JOURNAL, {"schema_version": 1, "kind": "x", "schema": 1})
        with self.assertRaisesRegex(ValueError, "cannot replace schema$"):
            versioned("unknown", {"schema": 1})
        with self.assertRaisesRegex(ValueError, "unknown interface contract"):
            versioned("unknown", {"kind": "x"})
        self.assertEqual(
            list(versioned(JOURNAL, {"run": "r", "kind": "x"}).items()),
            [("schema", "narwhal.journal"), ("schema_version", 1), ("run", "r"), ("kind", "x")],
        )
        with self.assertRaises(ValueError):
            validate_any_document({}, ())

    def test_jsonl_accepts_metadata_and_numbers_bad_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "rows.jsonl"
            rows = [
                {"meta": versioned(JOURNAL, {"kind": "fixture"})},
                versioned(JOURNAL, {"rid": "r"}),
            ]
            path.write_text("\n" + "\n".join(json.dumps(row) for row in rows))
            self.assertEqual(read_jsonl(path, JOURNAL), rows)
            path.write_text(json.dumps(rows[0]) + "\n{bad")
            with self.assertRaisesRegex(ContractVersionError, ":2:"):
                read_jsonl(path, JOURNAL)
            path.write_text("{bad")
            with self.assertRaisesRegex(ContractVersionError, "malformed JSON"):
                read_json(path, JOURNAL)
