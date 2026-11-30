"""Homogenisation rules (registry/normalise.py): a unit upstream enters with
attack and no defense gets its defense from attack, retroactively when the
registry never had one, never over an override or a recorded value; and the
validator refuses a unit that still has none."""

import copy
import unittest
from unittest import mock

from registry.db import init_db, load_registry_state, open_db
from registry.diff import diff
from registry.export import build_export
from registry.fetch import apply_overrides, build_snapshot
from registry.normalise import fill_unit_defense, report
from registry.sync import apply_plan
from registry.validate import check_unit_stats

from test_pipeline import FIXTURE_SET_KINDS, RAW_API, engine

_set_kinds = mock.patch("registry.export.load_sets", return_value=FIXTURE_SET_KINDS)


def setUpModule():
    _set_kinds.start()


def tearDownModule():
    _set_kinds.stop()


def raw_with(attack, defense, **extra):
    """The fixture with Apprentice Wizard (a Minion) entered as given."""
    raw = copy.deepcopy(RAW_API)
    raw[0]["engine"].update(attack=attack, defense=defense, **extra)
    return raw


def held_db(raw, as_of="2026-11-14"):
    con = open_db(":memory:")
    init_db(con)
    apply_plan(con, diff(load_registry_state(con), build_snapshot(copy.deepcopy(raw))), as_of)
    return con


class RuleTest(unittest.TestCase):
    def test_a_new_unit_without_defense_takes_its_attack(self):
        snapshot = build_snapshot(raw_with(4, None))
        result = fill_unit_defense(snapshot)
        self.assertEqual(snapshot["cards"]["Apprentice Wizard"]["defense"], 4)
        self.assertEqual(result.filled, ["Apprentice Wizard"])
        self.assertEqual(result.retroactive, {"Apprentice Wizard": {"defense"}})
        self.assertIn("defense filled from attack on 1 unit(s)", report(result)[0])

    def test_only_units_with_an_attack_are_filled(self):
        raw = raw_with(None, None)                       # a unit with no stat at all
        snapshot = build_snapshot(raw)
        self.assertEqual(fill_unit_defense(snapshot).filled, [])
        self.assertIsNone(snapshot["cards"]["Apprentice Wizard"]["defense"])
        site = build_snapshot(RAW_API)                   # Broken Site: not a unit
        self.assertEqual(fill_unit_defense(site).filled, [])

    def test_a_split_line_is_never_touched(self):
        snapshot = build_snapshot(raw_with(5, 3))
        self.assertEqual(fill_unit_defense(snapshot).filled, [])
        self.assertEqual(snapshot["cards"]["Apprentice Wizard"]["defense"], 3)

    def test_an_override_wins(self):
        snapshot = build_snapshot(raw_with(5, None))
        apply_overrides(snapshot, [{"match": {"card_name": "Apprentice Wizard"},
                                    "set_fields": {"defense": 3},
                                    "reason": "the card prints 5/3"}])
        self.assertEqual(fill_unit_defense(snapshot).filled, [])
        self.assertEqual(snapshot["cards"]["Apprentice Wizard"]["defense"], 3)

    def test_a_recorded_defense_equal_to_attack_is_kept(self):
        # The rule's own earlier fill: the next sync must change nothing.
        held = load_registry_state(held_db(raw_with(4, 4)))["cards"]
        snapshot = build_snapshot(raw_with(4, None))
        result = fill_unit_defense(snapshot, held)
        self.assertEqual((result.filled, result.left), (["Apprentice Wizard"], []))
        self.assertEqual(snapshot["cards"]["Apprentice Wizard"]["defense"], 4)

    def test_a_recorded_defense_is_left_for_a_person(self):
        held = load_registry_state(held_db(raw_with(5, 3)))["cards"]
        snapshot = build_snapshot(raw_with(5, None))
        result = fill_unit_defense(snapshot, held)
        self.assertEqual((result.filled, result.left), ([], ["Apprentice Wizard"]))
        self.assertIsNone(snapshot["cards"]["Apprentice Wizard"]["defense"])
        self.assertIn("record the printed value as an override", report(result)[0])

    def test_a_back_face_is_filled_the_same_way(self):
        back = engine(type="Minion", attack=2, defense=None, rules="", back=None)
        snapshot = build_snapshot(raw_with(1, 1, back=back))
        result = fill_unit_defense(snapshot)
        self.assertEqual(snapshot["cards"]["Apprentice Wizard"]["back"]["defense"], 2)
        self.assertEqual(result.filled, ["Apprentice Wizard (back)"])
        self.assertEqual(result.retroactive, {"Apprentice Wizard": {"back"}})


class SyncTest(unittest.TestCase):
    def test_the_fill_corrects_the_record_and_is_not_errata(self):
        # The registry took upstream's null on the day it arrived.
        con = held_db(raw_with(4, None))
        snapshot = build_snapshot(raw_with(4, None))
        result = fill_unit_defense(snapshot, load_registry_state(con)["cards"])
        plan = diff(load_registry_state(con), snapshot)
        self.assertEqual([u["name"] for u in plan["card_updates"]], ["Apprentice Wizard"])
        apply_plan(con, plan, "2026-11-30", result.retroactive)

        export = build_export(con)
        card = next(c for c in export["cards"] if c["name"] == "Apprentice Wizard")
        rows = [h for h in export["card_history"] if h["codex_id"] == card["codex_id"]]
        self.assertEqual((card["defense"], card["power"], card["errata"]), (4, 4, False))
        self.assertEqual([(r["valid_from"], r["valid_to"], r["defense"]) for r in rows],
                         [("2026-11-14", None, 4)])
        self.assertTrue(all(p["printed_as_current"] for p in export["printings"]
                            if p["codex_id"] == card["codex_id"]))


    def test_the_next_sync_is_a_no_op(self):
        con = held_db(raw_with(4, None))
        for as_of in ("2026-11-30", "2026-12-07"):
            snapshot = build_snapshot(raw_with(4, None))
            result = fill_unit_defense(snapshot, load_registry_state(con)["cards"])
            plan = diff(load_registry_state(con), snapshot)
            apply_plan(con, plan, as_of, result.retroactive)
        self.assertEqual(plan["card_updates"], [])
        export = build_export(con)
        card = next(c for c in export["cards"] if c["name"] == "Apprentice Wizard")
        rows = [h for h in export["card_history"] if h["codex_id"] == card["codex_id"]]
        self.assertEqual((card["defense"], card["errata"], len(rows)), (4, False, 1))


class ValidatorTest(unittest.TestCase):
    def test_a_unit_with_attack_and_no_defense_is_refused(self):
        export = build_export(held_db(raw_with(4, None)))
        errors = []
        check_unit_stats(export, errors)
        self.assertEqual(len(errors), 1)
        self.assertIn("Apprentice Wizard: a Minion with attack 4 and no defense", errors[0])

    def test_complete_and_statless_units_pass(self):
        for raw in (raw_with(4, 4), raw_with(5, 3), raw_with(None, None)):
            errors = []
            check_unit_stats(build_export(held_db(raw)), errors)
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
