"""What each set is: data/sets.json. A set code is a label, never a number,
so what a set is must be recorded; these tests pin that nothing is read
from a code's characters."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from registry.db import init_db, load_registry_state, open_db
from registry.diff import diff
from registry.export import SCHEMA_PATH, build_export
from registry.fetch import build_snapshot
from registry.symbols import check_symbols, load_symbols
from registry.sets import SYMBOLS, check_sets, is_release, load_set_metadata, load_sets
from registry.sync import apply_plan

from test_pipeline import RAW_API


def populated():
    con = open_db(":memory:")
    init_db(con)
    apply_plan(con, diff(load_registry_state(con), build_snapshot(copy.deepcopy(RAW_API))),
               "2026-08-19")
    return con


class LoadTest(unittest.TestCase):
    def load(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sets.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return load_sets(path)

    def test_symbol_enum_matches_export_schema(self):
        path = Path(__file__).resolve().parents[1] / SCHEMA_PATH
        schema = json.loads(path.read_text(encoding="utf-8"))
        # Python accepts None separately from the named marks in SYMBOLS.
        self.assertCountEqual(schema["$defs"]["setSymbol"]["enum"], [*SYMBOLS, None])

    def test_symbols_can_be_null_or_known_identifiers(self):
        entries = {"001": {"kind": "release", "set_symbol": "arthurian_legends"},
                   "002": {"kind": "release", "set_symbol": None}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sets.json"
            path.write_text(json.dumps({"sets": entries}), encoding="utf-8")
            self.assertEqual(load_set_metadata(path), entries)

    def test_dragonlord_is_unmarked_and_a_new_promo_is_unknown(self):
        metadata = load_set_metadata()
        self.assertEqual(metadata["005"]["set_symbol"], "absent")
        # Promos carry many marks or none, so nobody's guess is the default.
        self.assertIsNone(metadata["999"]["set_symbol"])

    def test_missing_symbol_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "set 001: .*symbol"):
            self.load({"sets": {"001": {"kind": "release"}}})

    def test_invalid_symbols_are_rejected(self):
        for value in ("unknown", "@", "", " ", " @", "@ ", "a\nb", 3, False, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "symbol"):
                self.load({"sets": {"001": {"kind": "release", "set_symbol": value}}})

    def test_the_committed_file_classifies_every_real_set(self):
        kinds = load_sets(Path(__file__).resolve().parent.parent / "data" / "sets.json")
        self.assertEqual(kinds["001"], "release")
        self.assertEqual(kinds["999"], "promo")
        self.assertEqual(kinds["CUR"], "registry")

    def test_mistakes_are_errors(self):
        for bad in ({"sets": {"001": {"kind": "booster", "set_symbol": None}}},
                    {"sets": {"001": {"kind": "release", "set_symbol": None, "extra": 1}}},
                    {"sets": {"001": "release"}},
                    {"sets": {"cur": {"kind": "registry", "set_symbol": None}}},    # ours are capitals
                    {"sets": {"998": {"kind": "registry", "set_symbol": None}}},    # never shaped like theirs
                    {"sets": []}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.load(bad)

    def test_a_missing_file_classifies_nothing(self):
        self.assertEqual(load_sets(Path(tempfile.gettempdir()) / "no-such-sets.json"), {})


class SymbolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "symbols.json"
        self.entry = {"set_symbol": "beta", "source": "Test fixture", "recorded": "2026-12-20"}

    def load(self, entries):
        self.path.write_text(json.dumps({"printings": entries}), encoding="utf-8")
        return load_symbols(self.path)

    def test_missing_or_empty_file_cannot_silently_restore_all_defaults(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            load_symbols(self.path)
        self.path.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid JSON"):
            load_symbols(self.path)
        with self.assertRaisesRegex(ValueError, "empty printings"):
            self.load({})

    def test_committed_exceptions_cover_promos_and_deck_reprints(self):
        symbols = load_symbols()
        for pid, expected in (("P000223", "team_covenant"), ("P000906", "alpha"),
                              ("P003089", "gothic"), ("P003090", "beta"),
                              ("P003092", "arthurian_legends"), ("P003093", "baldassares_travels")):
            with self.subTest(printing_id=pid):
                self.assertEqual(symbols[pid]["set_symbol"], expected)

    def test_alpha_investments_promo_marks(self):
        symbols = load_symbols()
        for pid in ("P000178", "P000302", "P002111", "P003060"):
            with self.subTest(printing_id=pid):
                self.assertEqual(symbols[pid]["set_symbol"], "alpha_investments")

    def test_unmarked_and_unknown_are_distinct_exceptions(self):
        for value in ("absent", None):
            entries = {"P000001": dict(self.entry, set_symbol=value)}
            self.assertEqual(self.load(entries), entries)

    def test_invalid_exceptions(self):
        for entry in (dict(self.entry, source=" "), dict(self.entry, set_symbol="unknown"),
                      dict(self.entry, recorded="2026-02-30"), dict(self.entry, extra=True),
                      {"set_symbol": "beta"}, None):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.load({"P000001": entry})
        with self.assertRaisesRegex(ValueError, "printing_id"):
            self.load({"P1": self.entry})
        self.path.write_text('{"printings":{"P000001":{},"P000001":{}}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load_symbols(self.path)

    def test_printing_mark_replaces_or_clears_the_default_without_changing_set(self):
        con = populated()
        self.addCleanup(con.close)
        base = build_export(con, symbols={})
        original = next(p for p in base["printings"] if p["set_code"] == "001")
        self.assertEqual(original["set_symbol"], "alpha")
        pid = original["printing_id"]
        for mark in ("beta", "absent", None):
            result = build_export(con, symbols=self.load({pid: dict(self.entry, set_symbol=mark)}))
            self.assertEqual(result["sets"], base["sets"])
            self.assertEqual(result["printings"], [dict(p, set_symbol=mark) if p == original else p
                                                   for p in base["printings"]])
        errors = []
        symbols = self.load({pid: dict(self.entry, set_symbol="alpha"), "P999999": self.entry})
        check_symbols(con, load_set_metadata(), symbols, errors)
        self.assertEqual(len(errors), 2)


class MeaningTest(unittest.TestCase):
    def test_a_release_is_what_is_recorded_not_what_a_code_looks_like(self):
        kinds = {"001": "release", "999": "promo", "998": "promo", "CUR": "registry", "ABC": "release"}
        self.assertTrue(is_release("001", kinds))
        self.assertFalse(is_release("998", kinds))    # three digits, still not a release
        self.assertFalse(is_release("002", kinds))    # three digits, but not recorded
        self.assertFalse(is_release("CUR", kinds))
        self.assertTrue(is_release("ABC", kinds))
        self.assertFalse(is_release(None, kinds))

    def test_export_includes_symbol_and_null_for_unrecorded_sets(self):
        con = populated()
        self.addCleanup(con.close)
        export = build_export(con)
        self.assertEqual({s["set_code"]: s["set_symbol"] for s in export["sets"]},
                         {"001": "alpha", "010": None})

    def test_the_export_carries_each_sets_kind_and_derives_released_with_from_it(self):
        con = populated()
        # The fixture's sets are 001 and 010. Call 010 a promo bucket: its
        # printings then belong to no release until one is recorded.
        export = build_export(con, set_kinds={"001": "release", "010": "promo"}, released_with={})
        self.assertEqual({s["set_code"]: s["kind"] for s in export["sets"]},
                         {"001": "release", "010": "promo"})
        by_set = {p["set_code"]: p["released_with"] for p in export["printings"]}
        self.assertEqual(by_set, {"001": "001", "010": None})

    def test_the_validator_refuses_a_set_nobody_classified(self):
        con = populated()
        errors = []
        check_sets(con, {"001": "release"}, errors)
        self.assertEqual(len(errors), 1)
        self.assertIn("set 010 is not classified", errors[0])
        errors = []
        check_sets(con, {"001": "release", "010": "registry"}, errors)
        self.assertIn("the registry's own", errors[0])
        errors = []
        check_sets(con, {"001": "release", "010": "release"}, errors)
        self.assertEqual(errors, [])


class CurioTest(unittest.TestCase):
    """Every curio is a card of its own, named as one."""

    def setUp(self):
        self.con = populated()
        self.kinds = {"001": "release", "010": "release", "CUR": "registry"}
        self.card_id, self.name = self.con.execute(
            "SELECT card_id, name FROM cards ORDER BY card_id LIMIT 1").fetchone()

    def errors(self):
        errors = []
        check_sets(self.con, self.kinds, errors)
        return errors

    def make_curio(self, name):
        self.con.execute("UPDATE cards SET name = ? WHERE card_id = ?", (name, self.card_id))
        self.con.execute("UPDATE printings SET set_code = 'CUR', origin = 'manual' "
                         "WHERE card_id = ?", (self.card_id,))

    def test_a_curio_card_named_as_one_passes(self):
        self.make_curio(self.name + " (Curio)")
        self.assertEqual(self.errors(), [])

    def test_a_curio_needs_the_suffix(self):
        self.make_curio(self.name)
        self.assertIn("its name ends with '(Curio)'", self.errors()[0])

    def test_a_curio_is_never_a_printing_of_a_played_card(self):
        # Another card's printing moved into CUR: that card has official
        # printings too.
        other = self.con.execute("SELECT card_id FROM printings GROUP BY card_id "
                                 "HAVING count(*) > 1 LIMIT 1").fetchone()[0]
        pid = self.con.execute("SELECT printing_id FROM printings WHERE card_id = ? LIMIT 1",
                               (other,)).fetchone()[0]
        self.con.execute("UPDATE printings SET set_code = 'CUR', origin = 'manual' "
                         "WHERE printing_id = ?", (pid,))
        self.assertIn("never a printing of a card that is played", self.errors()[0])

    def test_the_suffix_is_only_for_curios(self):
        self.con.execute("UPDATE cards SET name = 'Troll (Curio)' WHERE card_id = ?",
                         (self.card_id,))
        self.assertIn("named as a curio, but none of its printings is in CUR", self.errors()[0])


if __name__ == "__main__":
    unittest.main()
