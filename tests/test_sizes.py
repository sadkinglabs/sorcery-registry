"""How big a printing is: the rule (Token mini, everything else standard)
and data/sizes.json, the exceptions recorded by hand."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from registry.changes import diff_exports
from registry.export import build_export
from registry.ids import format_printing_id
from registry.sizes import check_sizes, default_size, load_sizes, size_of

from test_sets import populated

ROOT = Path(__file__).resolve().parent.parent
ENTRY = {"size": "Standard", "source": "Store listing.", "recorded": "2026-12-17"}


def token_fixture():
    """The pipeline fixture with its first card made a Token: its printings
    are the ones the rule calls mini."""
    con = populated()
    first = con.execute("SELECT min(card_id) AS id FROM cards").fetchone()["id"]
    con.execute("UPDATE cards SET category = 'Token' WHERE card_id = ?", (first,))
    tokens = [format_printing_id(r["printing_id"]) for r in con.execute(
        "SELECT printing_id FROM printings WHERE card_id = ? ORDER BY printing_id", (first,))]
    others = [format_printing_id(r["printing_id"]) for r in con.execute(
        "SELECT printing_id FROM printings WHERE card_id != ? ORDER BY printing_id", (first,))]
    return con, tokens, others


def export(con, sizes):
    return build_export(con, released_with={}, sizes=sizes)


class LoadTest(unittest.TestCase):
    def load(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sizes.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return load_sizes(path)

    def test_an_entry_loads_in_fixed_key_order(self):
        loaded = self.load({"printings": {"P000001": {"recorded": "2026-12-17", "size": "Mini",
                                                      "source": "Store listing."}}})
        self.assertEqual(list(loaded["P000001"]), ["size", "source", "recorded"])

    def test_mistakes_are_errors(self):
        for bad in ({"printings": {"P000001": {**ENTRY, "size": "small"}}},
                    {"printings": {"P000001": {**ENTRY, "size": "standard"}}},
                    {"printings": {"P000001": {"size": "Mini", "source": "x"}}},
                    {"printings": {"P000001": {**ENTRY, "extra": 1}}},
                    {"printings": {"P000001": {**ENTRY, "source": " "}}},
                    {"printings": {"P000001": {**ENTRY, "recorded": "2026-13-01"}}},
                    {"printings": {"C000001": ENTRY}},
                    {"printings": {"P000001": "Mini"}},
                    {"printings": [], },
                    {"printings": {}, "cards": {}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.load(bad)

    def test_a_missing_file_records_no_exceptions(self):
        self.assertEqual(load_sizes(Path(tempfile.gettempdir()) / "no-such-sizes.json"), {})

    def test_the_committed_file_loads_and_lists_only_standard_tokens(self):
        sizes = load_sizes(ROOT / "data" / "sizes.json")
        self.assertIn("P003080", sizes)                       # the Dust Foot Soldier
        self.assertEqual({e["size"] for e in sizes.values()}, {"Standard"})


class RuleTest(unittest.TestCase):
    def test_tokens_are_mini_and_everything_else_standard(self):
        self.assertEqual(default_size("Token"), "Mini")
        for category in ("Spell", "Site", "Avatar", None):
            self.assertEqual(default_size(category), "Standard")

    def test_a_recorded_exception_wins(self):
        sizes = {"P000002": ENTRY}
        self.assertEqual(size_of("P000002", "Token", sizes), "Standard")
        self.assertEqual(size_of("P000003", "Token", sizes), "Mini")


class ExportTest(unittest.TestCase):
    def test_every_printing_carries_a_size_after_finish(self):
        con, tokens, others = token_fixture()
        printings = {p["printing_id"]: p for p in export(con, {})["printings"]}
        for pid in tokens:
            self.assertEqual(printings[pid]["size"], "Mini")
        for pid in others:
            self.assertEqual(printings[pid]["size"], "Standard")
        keys = list(printings[tokens[0]])
        self.assertEqual(keys[keys.index("finish") + 1], "size")

    def test_an_exception_makes_one_token_printing_standard(self):
        con, tokens, _ = token_fixture()
        printings = {p["printing_id"]: p for p in export(con, {tokens[0]: ENTRY})["printings"]}
        self.assertEqual(printings[tokens[0]]["size"], "Standard")
        for pid in tokens[1:]:
            self.assertEqual(printings[pid]["size"], "Mini")


class CheckTest(unittest.TestCase):
    def test_an_exception_must_name_a_printing_and_depart_from_the_rule(self):
        con, tokens, others = token_fixture()
        errors = []
        check_sizes(con, {tokens[0]: ENTRY, others[0]: {**ENTRY, "size": "Mini"}}, errors)
        self.assertEqual(errors, [])
        check_sizes(con, {"P999999": ENTRY}, errors)
        check_sizes(con, {others[0]: ENTRY}, errors)                   # standard already
        check_sizes(con, {tokens[0]: {**ENTRY, "size": "Mini"}}, errors)  # mini already
        self.assertEqual(len(errors), 3)
        self.assertIn("not a printing", errors[0])
        self.assertIn("remove the entry", errors[1])


class ChangesTest(unittest.TestCase):
    def test_adding_size_reports_only_the_minis(self):
        con, tokens, _ = token_fixture()
        after = export(con, {})
        before = copy.deepcopy(after)
        for record in before["printings"]:
            del record["size"]
        changes = diff_exports(before, after, "v3.5.0", "v3.6.0")
        self.assertEqual([c["printing_id"] for c in changes["printings"]["changed"]], tokens)
        self.assertEqual({tuple(c["fields"]) for c in changes["printings"]["changed"]}, {("size",)})


if __name__ == "__main__":
    unittest.main()
