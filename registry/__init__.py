"""Sorcery: Contested Realm card identifier registry.

Stable integer identifiers for cards and printings, with the official
API slug demoted to an ordinary, mutable column.
"""

# v2: printings.card_number (INTEGER) became set_number (TEXT). The slug's
# leading digits are the set's number (001 = Alpha, 006 = Gothic), not a
# collector number - the official data has no within-set serialisation.
# v3: printings.set_code removed - it was a registry-invented slugification
# of the set name; sets are identified by their official facts, set_number
# and set_name. The export gains derived card_name on each printing.
# v4: export gains a derived top-level "sets" catalogue and per-card
# "set_numbers", a .sha256 checksum file, and a published JSON Schema
# (schema/registry.schema.json). No database changes.
# v5: slug ownership enforced - a slug can never move to a different
# printing_id (engine triggers + planner + validator).
# v6: name_history - card renames tracked like slug renames, seeded with
# current names; export gains the section; release manifest tooling added.
# v7: the upstream API was rebuilt and the registry mirrors its new shape.
# Cards gain category, slot, keywords, umbrellas and an optional back face;
# subtypes and elements are arrays; defence is spelled defense. Printings
# carry physical facts only (gameplay columns removed - the current rules
# belong to the card), set_number is set_code (it is a code, not a number),
# type_text is typeline, artist gains artist_slug, and released_at is the
# printing's own date. Upstream no longer marks errata (the UPDATED: text
# prefix is gone), so errata is now a registry-owned stored flag: seeded
# from the old marker, set whenever a sync observes a card's text change,
# and rules_history records every such change alongside it.
# v8: rules_history becomes card_history - one row per state of the whole
# gameplay face (stats, thresholds, elements, text, back), not just the
# text - so a reprint that changes a card's cost or power is recorded like
# a rewording. errata now means any gameplay field changed since printing.
# Export gains derived default_printing_id on cards and printed_as_current
# on printings.
# v9: every card, printing and set record carries the addresses it lives
# at - api_url (its JSON object on api.kairosarchive.net), kairos_url (its
# page on kairosarchive.net) - and printings and cards carry image_urls /
# image_status (null / "missing" until the image pipeline fills
# image_hash). All derived at export time from the ids, never stored. No
# database change.
# v10: power - a derived gameplay value on every face (card, back face,
# card_history rows): equal to attack when attack equals defense, else
# floor((attack + defense) / 2), null when either is null. image_status
# gains "lowres" as the images land. No database change.
# v11: card_history rows carry source - "api" for a face observed in the
# official API, "card" for a face recorded by hand from what is printed on
# the card (data/errata.json) so that printings whose printed text differs
# from the current text stop counting as showing current values. Database:
# card_history gains the source column.
# v12: cards and printings carry notes - what the registry knows that the
# official API does not say, each with its source and the day it was
# recorded (data/notes.json), read at export time. No database change.
# v13: printings carry size - "Standard" or "Mini", how big the card is.
# The rule (a Token printing is Mini, every other is Standard) applies at
# export time, and data/sizes.json records the exceptions, each with its
# source. No database change beyond the version.
# v14: sets carry a default set_symbol and printings carry the resolved mark.
# No database change beyond the version.
SCHEMA_VERSION = 14
API_URL = "https://api.sorcerytcg.com/api/cards"

# Where the published records live. api_url on every record points at the
# moving major alias (/v3/ is always the newest verified v3.x release), so
# a record fetched from any release root leads to the current record.
API_BASE = "https://api.kairosarchive.net/v3"
SITE_BASE = "https://kairosarchive.net"
IMAGE_BASE = "https://api.kairosarchive.net/images"
# The usage terms (docs/usage.md), advertised by index.json as "terms".
TERMS_URL = "https://github.com/sadkinglabs/sorcery-registry/blob/main/docs/usage.md"
