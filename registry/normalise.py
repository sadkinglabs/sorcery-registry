"""Homogenisation rules: one shape for data upstream enters in more than one.

The official API does not always enter the same fact the same way. These
rules run on every sync, after the overrides and before the diff, so the
registry holds one shape whatever upstream sent, and every sync report
lists what each rule did. An override always wins: it is applied first,
so a rule only ever fills a value nobody has stated.

Unit defense
    A unit (Minion or Avatar) prints one stat line. Upstream enters it as
    attack and defense, both set, and when the card prints a split line
    (Black Knight, 5/3) the two differ. From Frost Mage Vs. Lavamancer
    (set 008) on, upstream enters a unit with attack set and defense
    null: the card prints one number, and the null means "the same as
    attack", not "unknown". The rule fills defense from attack, and power
    (derived from the two) follows.

    The card always had that defense and only the record lacked it, so
    the fill is retroactive: it is written into every history row instead
    of reading as a change the card underwent (see sync.apply_plan). A
    card the registry already holds with the same value (this rule's own
    earlier fill) is filled again, so every later sync is a no-op. A card
    the registry holds with a different defense - a split line, which
    upstream now serves as null - is not filled: that cannot be read from
    attack, so it goes through as upstream serves it and the validator
    stops the release until a person records the printed value as an
    override.
"""

from typing import NamedTuple

UNIT_TYPES = ("Minion", "Avatar")


class Filled(NamedTuple):
    """What the rule did: the cards it filled, per card the fields to
    correct retroactively, and the cards it left for a person."""
    filled: list
    retroactive: dict
    left: list


def _needs_defense(face):
    return (face is not None and face.get("type") in UNIT_TYPES
            and face.get("attack") is not None and face.get("defense") is None)


def fill_unit_defense(snapshot, held=None):
    """Fill defense from attack on every unit face upstream left without
    one, in place. `held` is the registry's cards by name (the shape of
    db.load_registry_state); a card it holds with a real defense is left
    alone and reported."""
    held = held or {}
    filled, left, retroactive = [], [], {}
    for name, card in sorted(snapshot["cards"].items()):
        before = held.get(name)
        for field, face, held_face in (
                ("defense", card, before),
                ("back", card.get("back"), (before or {}).get("back"))):
            if not _needs_defense(face):
                continue
            recorded = None if held_face is None else held_face.get("defense")
            # A defense the registry recorded as anything but the attack is a
            # split line upstream has now dropped: not readable from attack.
            # One equal to the attack is this rule's own earlier fill (or a
            # card it agrees with), so filling again keeps every sync a no-op.
            if recorded is not None and recorded != face["attack"]:
                left.append(f"{name}{' (back)' if field == 'back' else ''}")
                continue
            face["defense"] = face["attack"]
            filled.append(f"{name}{' (back)' if field == 'back' else ''}")
            retroactive.setdefault(name, set()).add(field)
    return Filled(filled, retroactive, left)


def report(result):
    """Lines for the sync report, so every fill is visible to the reviewer."""
    lines = []
    if result.filled:
        lines.append(f"rule: defense filled from attack on {len(result.filled)} unit(s) "
                     f"upstream left without one: {', '.join(result.filled)}")
    for name in result.left:
        lines.append(f"rule: {name} has a recorded defense other than its attack and upstream "
                     f"now serves none; "
                     f"not filled - record the printed value as an override")
    return lines
