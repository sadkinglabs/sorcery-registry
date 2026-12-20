"""Invariant validation. Intended as the CI gate on every commit.

    python -m registry.validate                    # internal + export checks
    python -m registry.validate --against REF      # also append-only vs a git ref

Checks, in order:
 1. schema_version in the database matches the code.
 2. Foreign keys hold and the immutability triggers are still installed.
 3. No id exceeds its high-water counter (ids are only ever handed out
    by the counters, so an id above the counter means someone bypassed them).
 4. Every printing's current slug has exactly one open slug_history row,
    and that row agrees with the slug column, and no slug - current or
    historical - has ever referred to more than one printing.
 5. Every card has exactly one open name_history row and exactly one open
    card_history row, and each agrees with the card's columns.
 6. Regenerating the export from the database is byte-identical to the
    committed export file (nobody edited one without the other), each
    card's derived printing_ids list agrees with the printings table, and
    every record's api_url / kairos_url names that record's own id (and
    image_urls is present exactly when image_status says so).
 7. With --against REF: every codex_id and printing_id present in that
    commit's export still exists, printings still point at the same
    card, no card's printing_ids list shrank, the counters have not
    decreased, and any slug that changed is explained by slug_history.
    This is the append-only guarantee, checked against history rather
    than promised.
 8. Every note in data/notes.json is on a card or printing that exists.
 9. data/manual.json and the database agree: every manual record has an
    entry and holds what it says, manual printings own no slug, and
    data/released-with.json names only official promos.
10. Every set is classified in data/sets.json (release, promo or
    registry), and a set of the registry's own holds only manual records.
11. Every file in art/ is named for a printing recorded by hand, or for
    an official printing's face that data/image-decisions.json replaces
    with a reason, is the image its name says, and carries no metadata;
    data/images.json holds art only for such printings and faces, and
    every replaced face has its file (registry/art.py).
12. Every unit (Minion or Avatar) face with an attack has a defense
    (registry/normalise.py fills the half upstream leaves out).
13. Every entry in data/sizes.json names a printing that exists and
    gives it a size the rule (Token mini, else standard) does not.
14. data/symbols.json must contain exceptions. Each entry names an
    existing printing and differs from the default mark in data/sets.json.

Exit code 0 when every check passes, 1 with a list of violations otherwise.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from . import SCHEMA_VERSION
from .art import ART_DIR, check_art, check_held_art
from .errata import check_errata, load_errata
from .db import HISTORY_FIELDS, decode_field, face_of, get_meta, open_db
from .export import EXPORT_PATH, SCHEMA_PATH, build_export, checksum_path, render
from .images import load_images
from .normalise import UNIT_TYPES
from .ids import id_number
from .manual import check_manual, load_manual, load_released_with
from .sizes import check_sizes, load_sizes
from .sets import check_sets, kinds_from_metadata, load_set_metadata
from .symbols import check_symbols, load_symbols
from .notes import check_notes, load_notes

REQUIRED_TRIGGERS = {
    "cards_no_delete", "cards_id_immutable",
    "printings_no_delete", "printings_id_immutable", "printings_card_immutable",
    "slug_history_no_reassign", "printings_slug_owned_insert",
    "printings_slug_owned_update",
}


def check_internal(con, errors):
    if get_meta(con, "schema_version") != str(SCHEMA_VERSION):
        errors.append(f"schema_version mismatch: db={get_meta(con, 'schema_version')} code={SCHEMA_VERSION}")

    if con.execute("PRAGMA foreign_key_check").fetchall():
        errors.append("foreign_key_check reports dangling references")

    triggers = {row["name"] for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    for missing in sorted(REQUIRED_TRIGGERS - triggers):
        errors.append(f"immutability trigger missing: {missing}")

    for table, counter in (("cards", "next_card_id"), ("printings", "next_printing_id")):
        id_column = "card_id" if table == "cards" else "printing_id"
        top = con.execute(f"SELECT max({id_column}) AS m FROM {table}").fetchone()["m"] or 0
        next_id = int(get_meta(con, counter))
        if top >= next_id:
            errors.append(f"{table}: max {id_column} {top} >= counter {counter} {next_id}; "
                          f"an id was assigned without the counter")

    # A manual printing's slug is a prediction and has no history until
    # upstream confirms it (check_manual); every other printing's has one
    # open row.
    rows = con.execute("""
        SELECT p.printing_id, p.slug, p.origin,
               (SELECT count(*) FROM slug_history h
                 WHERE h.printing_id = p.printing_id AND h.valid_to IS NULL) AS open_rows,
               (SELECT h.slug FROM slug_history h
                 WHERE h.printing_id = p.printing_id AND h.valid_to IS NULL) AS open_slug
        FROM printings p""").fetchall()
    for row in rows:
        if row["origin"] == "manual":
            continue
        if row["open_rows"] != 1:
            errors.append(f"printing {row['printing_id']}: {row['open_rows']} open slug_history rows, expected 1")
        elif row["open_slug"] != row["slug"]:
            errors.append(f"printing {row['printing_id']}: slug column {row['slug']!r} "
                          f"disagrees with open history row {row['open_slug']!r}")

    # Card names get the same open-row treatment as slugs, so an old name
    # stays resolvable. Names are not owned, so there is no ownership check.
    rows = con.execute("""
        SELECT c.card_id, c.name,
               (SELECT count(*) FROM name_history h
                 WHERE h.card_id = c.card_id AND h.valid_to IS NULL) AS open_rows,
               (SELECT h.name FROM name_history h
                 WHERE h.card_id = c.card_id AND h.valid_to IS NULL) AS open_name
        FROM cards c""").fetchall()
    for row in rows:
        if row["open_rows"] != 1:
            errors.append(f"card {row['card_id']}: {row['open_rows']} open name_history rows, expected 1")
        elif row["open_name"] != row["name"]:
            errors.append(f"card {row['card_id']}: name column {row['name']!r} "
                          f"disagrees with open history row {row['open_name']!r}")

    # The card's current face is the open card_history row, the same way
    # its current name is the open name_history row.
    rows = con.execute("""
        SELECT c.*,
               (SELECT count(*) FROM card_history h
                 WHERE h.card_id = c.card_id AND h.valid_to IS NULL) AS open_rows,
               (SELECT h.face FROM card_history h
                 WHERE h.card_id = c.card_id AND h.valid_to IS NULL) AS open_face
        FROM cards c""").fetchall()
    for row in rows:
        if row["open_rows"] != 1:
            errors.append(f"card {row['card_id']}: {row['open_rows']} open card_history rows, expected 1")
        elif row["open_face"] != face_of({f: decode_field(f, row[f]) for f in HISTORY_FIELDS}):
            errors.append(f"card {row['card_id']}: gameplay columns disagree "
                          f"with its open card_history row")

    # A pinned default printing must be one of the card's own printings.
    for row in con.execute("""
        SELECT c.card_id, c.default_printing_id AS pinned, p.card_id AS owner
        FROM cards c LEFT JOIN printings p ON p.printing_id = c.default_printing_id
        WHERE c.default_printing_id IS NOT NULL"""):
        if row["owner"] != row["card_id"]:
            errors.append(f"card {row['card_id']}: default_printing_id {row['pinned']} "
                          f"is not one of its printings")

    # A slug belongs permanently to one printing: every slug the registry has
    # ever used, current or historical, must name exactly one printing_id.
    owners = {}
    for row in con.execute("""
        SELECT slug, printing_id FROM slug_history
        UNION
        SELECT slug, printing_id FROM printings"""):
        owners.setdefault(row["slug"], set()).add(row["printing_id"])
    for slug in sorted(owners):
        if len(owners[slug]) > 1:
            errors.append(f"slug {slug!r} refers to more than one printing: "
                          f"{sorted(owners[slug])}")


def check_export_matches(con, export_path, errors):
    export_path = Path(export_path)
    if not export_path.exists():
        errors.append(f"export file missing: {export_path}")
        return
    regenerated = render(build_export(con))
    committed = export_path.read_text(encoding="utf-8")
    if regenerated != committed:
        errors.append(f"{export_path} is not what the database produces; "
                      f"regenerate it with python -m registry.export")

    sha_path = checksum_path(export_path)
    if not sha_path.exists():
        errors.append(f"checksum file missing: {sha_path}")
    else:
        import hashlib
        actual = hashlib.sha256(committed.encode("utf-8")).hexdigest()
        stated = sha_path.read_text(encoding="utf-8").split()[0]
        if actual != stated:
            errors.append(f"{sha_path} does not match {export_path}; "
                          f"regenerate both with python -m registry.export")

    # Schema validation runs when the jsonschema package is available
    # (CI installs it); locally it degrades to a note, keeping the
    # pipeline stdlib-only.
    if SCHEMA_PATH.exists():
        try:
            import jsonschema
        except ImportError:
            print("note: jsonschema not installed, skipping schema validation")
        else:
            schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
            validator = jsonschema.Draft202012Validator(schema)
            for error in validator.iter_errors(json.loads(committed)):
                path = "/".join(str(p) for p in error.absolute_path)
                errors.append(f"schema violation at /{path}: {error.message[:120]}")
                if len(errors) > 20:
                    break
    else:
        errors.append(f"schema file missing: {SCHEMA_PATH}")

    # Both directions of the card <-> printing link must tell the same story.
    export = build_export(con)
    forward = {}
    for printing in export["printings"]:
        forward.setdefault(printing["codex_id"], set()).add(printing["printing_id"])
    for card in export["cards"]:
        listed = set(card["printing_ids"])
        actual = forward.get(card["codex_id"], set())
        if listed != actual:
            errors.append(f"card {card['codex_id']}: printing_ids {sorted(listed)} "
                          f"disagrees with the printings table {sorted(actual)}")
        if card["printing_ids"] != sorted(card["printing_ids"]):
            errors.append(f"card {card['codex_id']}: printing_ids is not sorted")
    check_addresses(export, errors)
    check_unit_stats(export, errors)
    images = load_images()
    check_images(export, images, errors)
    check_art(export, ART_DIR, errors)
    check_held_art(export, images, errors)


def check_unit_stats(export, errors):
    """Every unit face with an attack has a defense: a unit prints one stat
    line, and a missing half is a gap in the record, never a fact about the
    card (registry/normalise.py fills the one upstream leaves out)."""
    for card in export["cards"]:
        for label, face in ((card["name"], card), (f"{card['name']} (back)", card.get("back"))):
            if (face is not None and face.get("type") in UNIT_TYPES
                    and face.get("attack") is not None and face.get("defense") is None):
                errors.append(f"card {card['codex_id']} {label}: a {face['type']} with attack "
                              f"{face['attack']} and no defense; record the printed value as "
                              f"an override in data/overrides.json")


def check_addresses(export, errors):
    """Every record's addresses point at that record and nothing else, and
    the image fields agree with each other. Pure, so it can run on any
    export - the committed one, a tampered one in a test."""
    def check(kind, record, key, own_id):
        for field in ("api_url", "kairos_url"):
            url = record.get(field)
            if own_id is None:
                if url is not None:
                    errors.append(f"{kind} without a {key} carries {field} {url!r}")
                continue
            if not isinstance(url, str) or f"/{own_id}" not in url:
                errors.append(f"{kind} {own_id}: {field} {url!r} does not name it")
            elif not url.endswith(own_id) and not url.endswith(f"{own_id}.json"):
                errors.append(f"{kind} {own_id}: {field} {url!r} does not end at it")

    def check_image(kind, own_id, record):
        has_urls = record.get("image_urls") is not None
        status = record.get("image_status")
        if has_urls != (status in ("ok", "lowres")):
            errors.append(f"{kind} {own_id}: image_status {status!r} disagrees with "
                          f"image_urls being {'present' if has_urls else 'null'}")
        if has_urls and not all(own_id in url for url in record["image_urls"].values()):
            errors.append(f"{kind} {own_id}: image_urls do not name it")

    for card in export["cards"]:
        check("card", card, "codex_id", card["codex_id"])
        if card.get("default_printing_id") is not None:
            check_image("card", card["default_printing_id"], card)
        elif card.get("image_urls") is not None:
            errors.append(f"card {card['codex_id']}: image_urls without a default printing")
    for printing in export["printings"]:
        check("printing", printing, "printing_id", printing["printing_id"])
        check_image("printing", printing["printing_id"], printing)
    for set_entry in export["sets"]:
        check("set", set_entry, "set_code", set_entry["set_code"])


def check_images(export, images, errors):
    """data/images.json may only name printings that exist, and a back
    image only for a printing that has a back face; every held face must
    show up in the export exactly as held."""
    by_id = {p["printing_id"]: p for p in export["printings"]}
    for pid, faces in images.get("printings", {}).items():
        printing = by_id.get(pid)
        if printing is None:
            errors.append(f"data/images.json names unknown printing {pid}")
            continue
        for face, held in faces.items():
            if face == "back" and printing["back"] is None:
                errors.append(f"data/images.json holds a back image for {pid}, which has no back face")
                continue
            urls = printing["image_urls"] if face == "front" else printing["back"]["image_urls"]
            if not urls or held["key"] not in urls["small"]:
                errors.append(f"{pid} {face}: export does not carry the held key {held['key']}")


def check_against_ref(con, ref, export_path, errors):
    result = subprocess.run(
        ["git", "show", f"{ref}:{Path(export_path).as_posix()}"],
        capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        print(f"note: no export at {ref}, skipping history check (first commit?)")
        return
    old = json.loads(result.stdout)
    new = build_export(con)

    # Ids are compared by their number so the check spans format changes
    # (exports from before the C/P-prefixed form carry bare integers), and
    # the card-level id is read under both its old name (card_id) and its
    # current one (codex_id).
    def codex_id_of(record):
        return record["codex_id"] if "codex_id" in record else record["card_id"]

    new_cards = {id_number(codex_id_of(c)): c for c in new["cards"]}
    for card in old["cards"]:
        current = new_cards.get(id_number(codex_id_of(card)))
        if current is None:
            errors.append(f"codex_id {codex_id_of(card)} ({card['name']!r}) existed at {ref} and is gone")
            continue
        # printing_ids may only ever grow ("printing_ids" guard: exports
        # from before the field existed have nothing to compare against).
        lost = ({id_number(p) for p in card.get("printing_ids", [])}
                - {id_number(p) for p in current["printing_ids"]})
        if lost:
            errors.append(f"codex_id {codex_id_of(card)}: printings {sorted(lost)} "
                          f"were listed at {ref} and are gone")

    new_printings = {id_number(p["printing_id"]): p for p in new["printings"]}
    history = {}
    for row in new["slug_history"]:
        history.setdefault(id_number(row["printing_id"]), set()).add(row["slug"])
    for printing in old["printings"]:
        pid = id_number(printing["printing_id"])
        current = new_printings.get(pid)
        if current is None:
            errors.append(f"printing_id {pid} ({printing['slug']!r}) existed at {ref} and is gone")
            continue
        if id_number(codex_id_of(current)) != id_number(codex_id_of(printing)):
            errors.append(f"printing_id {pid} moved from card {codex_id_of(printing)} "
                          f"to card {codex_id_of(current)}")
        # A manual printing's predicted slug owned nothing: it may be
        # replaced by upstream's on confirmation without leaving history.
        was_manual = printing.get("origin") == "manual"
        if current["slug"] != printing["slug"] and not was_manual \
                and printing["slug"] not in history.get(pid, set()):
            errors.append(f"printing_id {pid} slug changed {printing['slug']!r} -> "
                          f"{current['slug']!r} without a slug_history record")

    for key in ("cards", "printings", "slug_history"):
        if key in old["header"] and new["header"][key] < old["header"][key]:
            errors.append(f"{key} count decreased: {old['header'][key]} -> {new['header'][key]}")


def main():
    parser = argparse.ArgumentParser(description="Validate registry invariants.")
    parser.add_argument("--db", default="registry.sqlite")
    parser.add_argument("--export", default=str(EXPORT_PATH))
    parser.add_argument("--against", help="git ref whose export must be a subset of the current one")
    args = parser.parse_args()

    if not Path(args.db).exists():
        sys.exit(f"database not found: {args.db}")
    con = open_db(args.db)

    errors = []
    check_internal(con, errors)
    check_errata(con, load_errata(), errors)
    check_notes(con, load_notes(), errors)
    check_sizes(con, load_sizes(), errors)
    metadata = load_set_metadata()
    kinds = kinds_from_metadata(metadata)
    check_symbols(con, metadata, load_symbols(), errors)
    check_sets(con, kinds, errors)
    check_manual(con, load_manual(kinds=kinds), load_released_with(kinds=kinds), errors, kinds=kinds)
    check_export_matches(con, args.export, errors)
    if args.against:
        check_against_ref(con, args.against, args.export, errors)

    if errors:
        print(f"FAIL: {len(errors)} invariant violation(s)")
        for error in errors:
            print(f"  - {error}")
        return 1
    print("OK: all invariants hold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
