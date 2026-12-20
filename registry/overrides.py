"""Separate upstream corrections from printing symbols in data/overrides.json.

Only the registry knows printing IDs. Apply their marks at export time,
after matching, so they survive upstream slug changes.
"""

import json
import re
from pathlib import Path
from typing import NamedTuple

from .ids import format_printing_id
from .sets import check_symbol

OVERRIDES_PATH = Path("data") / "overrides.json"


class Overrides(NamedTuple):
    corrections: list
    symbols: dict


def read_overrides(path=OVERRIDES_PATH):
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected a list of overrides")
    corrections, symbols = [], {}
    for i, entry in enumerate(entries):
        where = f"{path}: override {i + 1}"
        if not isinstance(entry, dict) or not isinstance(entry.get("match"), dict):
            raise ValueError(f"{where}: expected a match object")
        match = entry["match"]
        fields = entry.get("set_fields")
        if not isinstance(fields, dict):
            raise ValueError(f"{where}: expected a set_fields object")
        if "printing_id" not in match and "symbol" not in fields:
            corrections.append(entry)
            continue
        if (set(entry) != {"match", "set_fields", "reason"} or
                set(match) != {"printing_id"} or set(fields) != {"symbol"}):
            raise ValueError(f"{where}: a symbol override requires only printing_id, symbol and reason")
        pid = match["printing_id"]
        if not isinstance(pid, str) or not re.fullmatch(r"P[0-9]{6}", pid):
            raise ValueError(f"{where}: invalid printing_id {pid!r}")
        if pid in symbols:
            raise ValueError(f"{where}: duplicate symbol override for {pid}")
        if not isinstance(entry["reason"], str) or not entry["reason"].strip():
            raise ValueError(f"{where}: a reason is required for {pid}")
        check_symbol(fields["symbol"], f"{where}: {pid}")
        symbols[pid] = fields["symbol"]
    return Overrides(corrections, symbols)


def check_symbol_overrides(con, metadata, symbols, errors):
    sets = {format_printing_id(pid): code for pid, code in
            con.execute("SELECT printing_id, set_code FROM printings")}
    for pid, symbol in symbols.items():
        if pid not in sets:
            errors.append(f"{OVERRIDES_PATH}: unknown printing {pid}")
        elif symbol == metadata.get(sets[pid], {}).get("symbol"):
            errors.append(f"{OVERRIDES_PATH}: {pid} already has the set's default symbol")
