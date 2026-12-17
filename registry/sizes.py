"""Sizes: how big a printing is in the hand. data/sizes.json.

Most of the game is printed on standard cards. Many tokens are printed on
mini cards, half the size, and the same token can come in both: the usual
Foot Soldier is a mini, but the Dust store version is full size. The
official API does not say which, so the registry records it.

The rule, applied at export time to every printing:

    a printing of a card whose category is Token is "Mini",
    every other printing is "Standard",
    unless data/sizes.json names the printing, which wins.

    {"printings": {"P003077": {"size": "Standard", "source": "...",
                               "recorded": "2026-12-17"}}}

So the file lists only the exceptions, each with where the fact came from
and when it was written down. An entry that says what the rule already
says is refused: it would hide the exception the rule does not need.

The file is shape-checked on load, and check_sizes() is the validator's
view: every entry names a printing that exists, and departs from the rule.
"""

import datetime
import json
import re
from pathlib import Path

from .ids import format_printing_id

SIZES_PATH = Path("data") / "sizes.json"

# Spelled like every other value the registry carries (finish Standard,
# category Token): capitalised.
SIZES = ("Standard", "Mini")
ENTRY_KEYS = ("size", "source", "recorded")
PRINTING_ID = re.compile(r"^P\d{6}$")


def default_size(category):
    """The size the rule gives a printing of a card in this category."""
    return "Mini" if category == "Token" else "Standard"


def size_of(printing_id, category, sizes):
    """The published size: the recorded exception, else the rule."""
    entry = sizes.get(printing_id)
    return entry["size"] if entry else default_size(category)


def _text(where, entry, key):
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: {key} must be a non-empty string")
    if value != value.strip():
        raise ValueError(f"{where}: {key} has leading or trailing whitespace")
    return value


def _date(where, entry):
    value = entry.get("recorded")
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"{where}: recorded must be a date, YYYY-MM-DD")
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{where}: recorded must be a date, YYYY-MM-DD") from None
    return value


def load_sizes(path=SIZES_PATH):
    """{printing_id: {"size", "source", "recorded"}}. A missing file means
    no exceptions: every printing takes the rule."""
    path = Path(path)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("printings"), dict):
        raise ValueError(f"{path}: expected an object with a printings map")
    extra = sorted(set(data) - {"_comment", "printings"})
    if extra:
        raise ValueError(f"{path}: unknown key(s) {', '.join(extra)}")
    out = {}
    for pid, entry in data["printings"].items():
        where = f"{path}: {pid}"
        if not PRINTING_ID.match(pid):
            raise ValueError(f"{where}: not a printing id")
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: expected an object")
        unknown = sorted(set(entry) - set(ENTRY_KEYS))
        missing = [k for k in ENTRY_KEYS if k not in entry]
        if unknown:
            raise ValueError(f"{where}: unknown key(s) {', '.join(unknown)}")
        if missing:
            raise ValueError(f"{where}: missing {', '.join(missing)}")
        if entry["size"] not in SIZES:
            raise ValueError(f"{where}: size must be one of {', '.join(SIZES)}")
        out[pid] = {"size": entry["size"], "source": _text(where, entry, "source"),
                    "recorded": _date(where, entry)}
    return out


def check_sizes(con, sizes, errors):
    """The validator's view: every entry names a printing, and says
    something the rule does not."""
    category = {format_printing_id(row["printing_id"]): row["category"]
                for row in con.execute(
                    "SELECT p.printing_id, c.category FROM printings p "
                    "JOIN cards c ON c.card_id = p.card_id")}
    for pid, entry in sizes.items():
        if pid not in category:
            errors.append(f"data/sizes.json names {pid}, which is not a printing in the registry")
        elif entry["size"] == default_size(category[pid]):
            errors.append(f"data/sizes.json gives {pid} size {entry['size']}, which the rule "
                          f"already gives a {category[pid] or 'card'}; remove the entry")
