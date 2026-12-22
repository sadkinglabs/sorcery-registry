"""Printing marks that differ from their set default, keyed by stable printing ID.

An omitted printing inherits its set mark. An explicit null means unknown
and "absent" means that the printing has no mark.
"""

import datetime
import json
import re
from pathlib import Path

from .ids import format_printing_id
from .sets import check_symbol

SYMBOLS_PATH = Path("data") / "symbols.json"


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def load_symbols(path=SYMBOLS_PATH):
    """Read the printing exceptions and validate their provenance."""
    path = Path(path)
    # Falling back to defaults here would erase all recorded exceptions.
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    except FileNotFoundError:
        raise ValueError(f"{path}: required symbol exceptions file is missing") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("printings"), dict):
        raise ValueError(f"{path}: expected an object with a printings map")
    if set(data) - {"_comment", "printings"}:
        raise ValueError(f"{path}: unexpected key outside printings")
    if not data["printings"]:
        raise ValueError(f"{path}: empty printings map would discard all symbol exceptions")
    for pid, entry in data["printings"].items():
        where = f"{path}: {pid}"
        if not re.fullmatch(r"P[0-9]{6}", pid):
            raise ValueError(f"{where}: invalid printing_id")
        if not isinstance(entry, dict) or set(entry) != {"set_symbol", "source", "recorded"}:
            raise ValueError(f"{where}: expected set_symbol, source and recorded")
        check_symbol(entry["set_symbol"], where)
        source = entry["source"]
        if not isinstance(source, str) or not source or source != source.strip():
            raise ValueError(f"{where}: expected a non-empty, trimmed source")
        date = entry["recorded"]
        try:
            if not isinstance(date, str) or datetime.date.fromisoformat(date).isoformat() != date:
                raise ValueError
        except ValueError:
            raise ValueError(f"{where}: recorded must be a date, YYYY-MM-DD") from None
    return data["printings"]


def check_symbols(con, metadata, symbols, errors):
    sets = {format_printing_id(pid): code for pid, code in
            con.execute("SELECT printing_id, set_code FROM printings")}
    for pid, entry in symbols.items():
        if pid not in sets:
            errors.append(f"{SYMBOLS_PATH}: unknown printing {pid}")
        elif entry["set_symbol"] == metadata.get(sets[pid], {}).get("set_symbol"):
            errors.append(f"{SYMBOLS_PATH}: {pid} already has the set's default symbol")
