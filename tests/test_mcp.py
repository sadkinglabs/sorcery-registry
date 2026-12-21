"""Tests for the MCP server's query layer (the Registry index). The MCP
wiring itself is a thin declaration over these functions and needs the mcp
package, so it is exercised by running the server, not unit-tested here."""

import copy
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import mcp_server
from mcp_server import Registry, card_ref, printing_ref

def _printing(printing_id, codex_id, set_name, set_code, released_at, slug,
              finish="Standard", artist="A", product="Booster",
              image_status="missing", image_urls=None):
    return {"printing_id": printing_id, "codex_id": codex_id, "set_name": set_name,
            "set_code": set_code, "released_at": released_at, "product": product,
            "finish": finish, "slug": slug, "artist": artist,
            "artist_slug": artist.lower(), "flavour_text": None, "typeline": "",
            "back": None, "image_hash": None, "retired_at": None,
            "image_status": image_status, "image_urls": image_urls}


DATA = {
    "header": {"schema_version": 7, "source": "test", "cards": 2,
               "printings": 3, "slug_history": 4},
    "cards": [
        {"codex_id": "C000001", "name": "Apprentice Wizard", "type": "Minion",
         "category": "Spell", "rarity": "Ordinary", "slot": "Ordinary",
         "subtypes": ["Mortal"], "elements": ["Air"],
         "keywords": ["Spellcaster", "Genesis"], "umbrellas": [],
         "cost": 3, "attack": 1, "defense": 1, "power": 1, "life": None,
         "thr_air": 1, "thr_earth": 0, "thr_fire": 0, "thr_water": 0,
         "rules_text": "Spellcaster", "back": None, "errata": False,
         "set_codes": ["001", "002"], "printing_ids": ["P000001", "P000002"],
         "image_status": "missing", "image_urls": None},
        {"codex_id": "C000002", "name": "Witch", "type": "Minion",
         "category": "Spell", "rarity": "Elite", "slot": "Elite",
         "subtypes": ["Mortal"], "elements": ["Water", "Air"],
         "keywords": ["Spellcaster"], "umbrellas": ["Evil"],
         "cost": 2, "attack": 3, "defense": 1, "power": 2, "life": None,
         "thr_air": 0, "thr_earth": 0, "thr_fire": 0, "thr_water": 1,
         "rules_text": "Curse.", "back": None, "errata": True,
         "set_codes": ["001"], "printing_ids": ["P000003"],
         "image_status": "ok",
         "image_urls": {"small": "https://api.kairosarchive.net/images/P000003.abc123.small.webp",
                        "normal": "https://api.kairosarchive.net/images/P000003.abc123.normal.webp",
                        "large": "https://api.kairosarchive.net/images/P000003.abc123.large.webp",
                        "original": "https://api.kairosarchive.net/images/P000003.abc123.original.png"}},
    ],
    "printings": [
        _printing("P000001", "C000001", "Alpha", "001", "2023-06-22",
                  "001-apprentice_wizard-b-s"),
        _printing("P000002", "C000001", "Beta", "002", "2023-10-06",
                  "002-apprentice_wizard-b-f", finish="Foil"),
        _printing("P000003", "C000002", "Alpha", "001", "2023-06-22",
                  "004-witch_x-b-s", artist="B", image_status="ok",
                  image_urls={"small": "https://api.kairosarchive.net/images/P000003.abc123.small.webp",
                              "normal": "https://api.kairosarchive.net/images/P000003.abc123.normal.webp",
                              "large": "https://api.kairosarchive.net/images/P000003.abc123.large.webp",
                              "original": "https://api.kairosarchive.net/images/P000003.abc123.original.png"}),
    ],
    "slug_history": [
        {"slug": "001-apprentice_wizard-b-s", "printing_id": "P000001",
         "valid_from": "2026-08-19", "valid_to": None},
        {"slug": "002-apprentice_wizard-b-f", "printing_id": "P000002",
         "valid_from": "2026-08-19", "valid_to": None},
        {"slug": "004-witch-b-s", "printing_id": "P000003",
         "valid_from": "2026-08-19", "valid_to": "2026-08-20"},
        {"slug": "004-witch_x-b-s", "printing_id": "P000003",
         "valid_from": "2026-08-20", "valid_to": None},
    ],
}


class IdFormatTest(unittest.TestCase):
    def test_every_spelling_normalises(self):
        for value in ("C000042", "c000042", "000042", "42", 42):
            self.assertEqual(card_ref(value), "C000042")
        for value in ("P000042", "000042", 42):
            self.assertEqual(printing_ref(value), "P000042")

    def test_legacy_integer_export_is_normalised_on_load(self):
        legacy = copy.deepcopy(DATA)
        for card in legacy["cards"]:
            card["codex_id"] = int(card["codex_id"][1:])
            del card["printing_ids"]
        for printing in legacy["printings"]:
            printing["printing_id"] = int(printing["printing_id"][1:])
            printing["codex_id"] = int(printing["codex_id"][1:])
        for row in legacy["slug_history"]:
            row["printing_id"] = int(row["printing_id"][1:])
        reg = Registry(legacy)
        result = reg.resolve_slug("004-witch-b-s")
        self.assertEqual(result["printing_id"], "P000003")
        self.assertEqual(result["codex_id"], "C000002")

    def test_former_card_id_key_is_renamed_on_load(self):
        legacy = copy.deepcopy(DATA)
        for card in legacy["cards"]:
            card["card_id"] = card.pop("codex_id")
        for printing in legacy["printings"]:
            printing["card_id"] = printing.pop("codex_id")
        reg = Registry(legacy)
        self.assertEqual(reg.resolve_slug("004-witch-b-s")["codex_id"], "C000002")
        self.assertEqual(reg.get_card("C000002")["name"], "Witch")


class ResolveSlugTest(unittest.TestCase):
    def setUp(self):
        self.reg = Registry(copy.deepcopy(DATA))

    def test_current_slug_resolves(self):
        result = self.reg.resolve_slug("001-apprentice_wizard-b-s")
        self.assertTrue(result["found"])
        self.assertEqual(result["printing_id"], "P000001")
        self.assertEqual(result["codex_id"], "C000001")
        self.assertTrue(result["queried_slug_is_current"])

    def test_historical_slug_resolves_to_same_printing(self):
        # The killer feature: a pre-rename slug still finds its printing.
        result = self.reg.resolve_slug("004-witch-b-s")
        self.assertTrue(result["found"])
        self.assertEqual(result["printing_id"], "P000003")
        self.assertEqual(result["current_slug"], "004-witch_x-b-s")
        self.assertFalse(result["queried_slug_is_current"])

    def test_unknown_slug_reports_not_found(self):
        self.assertFalse(self.reg.resolve_slug("999-nothing-b-s")["found"])

    def test_conflicting_slug_refuses_to_guess(self):
        # Corrupt data: one slug claimed by two printings. Last-write-wins
        # would silently pick a winner, which is the one thing the registry
        # must never do.
        data = copy.deepcopy(DATA)
        data["slug_history"].append(
            {"slug": "004-witch-b-s", "printing_id": "P000001",
             "valid_from": "2026-08-21", "valid_to": None})
        reg = Registry(data)
        self.assertIn("004-witch-b-s", reg.conflicted_slugs)
        result = reg.resolve_slug("004-witch-b-s")
        self.assertFalse(result["found"])
        self.assertIn("registry invariant violated", result["error"])
        # Everything else still resolves normally.
        self.assertTrue(reg.resolve_slug("001-apprentice_wizard-b-s")["found"])


class LookupTest(unittest.TestCase):
    def setUp(self):
        self.reg = Registry(copy.deepcopy(DATA))

    def test_get_card_bundles_all_printings(self):
        card = self.reg.get_card("C000001")
        self.assertTrue(card["found"])
        self.assertEqual(card["name"], "Apprentice Wizard")
        self.assertEqual([p["printing_id"] for p in card["printings"]],
                         ["P000001", "P000002"])
        self.assertEqual(card["printings"][1]["finish"], "Foil")

    def test_flexible_id_input(self):
        # Bare numbers and unpadded strings are accepted as lookup input.
        self.assertEqual(self.reg.get_card(1)["name"], "Apprentice Wizard")
        self.assertEqual(self.reg.get_card("2")["name"], "Witch")
        self.assertEqual(self.reg.get_printing(3)["slug"], "004-witch_x-b-s")

    def test_get_printing_carries_card_name(self):
        printing = self.reg.get_printing("P000003")
        self.assertTrue(printing["found"])
        self.assertEqual(printing["card_name"], "Witch")
        self.assertEqual(printing["slug"], "004-witch_x-b-s")

    def test_missing_ids_report_not_found(self):
        self.assertFalse(self.reg.get_card(99)["found"])
        self.assertFalse(self.reg.get_printing("P000099")["found"])

    def test_get_card_surfaces_power_and_image_fields(self):
        # power and image_status/image_urls are whole-record fields that
        # get_card must pass through untouched (it spreads the card dict).
        card = self.reg.get_card("C000002")
        self.assertEqual(card["power"], 2)  # attack 3, defense 1 -> floor(4/2)
        self.assertEqual(card["image_status"], "ok")
        self.assertEqual(card["image_urls"]["normal"],
                         "https://api.kairosarchive.net/images/P000003.abc123.normal.webp")

    def test_get_printing_surfaces_image_fields(self):
        printing = self.reg.get_printing("P000001")
        self.assertEqual(printing["image_status"], "missing")
        self.assertIsNone(printing["image_urls"])
        printing = self.reg.get_printing("P000003")
        self.assertEqual(printing["image_status"], "ok")
        self.assertIn("large", printing["image_urls"])


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.reg = Registry(copy.deepcopy(DATA))

    def test_name_substring_case_insensitive(self):
        result = self.reg.search_cards(name="wiTCH")
        self.assertEqual([c["name"] for c in result["cards"]], ["Witch"])

    def test_filters_combine(self):
        result = self.reg.search_cards(type="Minion", element="Water")
        self.assertEqual([c["codex_id"] for c in result["cards"]], ["C000002"])
        result = self.reg.search_cards(card_set="Beta")
        self.assertEqual([c["codex_id"] for c in result["cards"]], ["C000001"])

    def test_element_matches_any_of_a_multi_element_card(self):
        # Witch is Water and Air: an Air search finds both cards.
        result = self.reg.search_cards(element="air")
        self.assertEqual([c["codex_id"] for c in result["cards"]], ["C000001", "C000002"])

    def test_keyword_and_category_filters(self):
        result = self.reg.search_cards(keyword="genesis")
        self.assertEqual([c["name"] for c in result["cards"]], ["Apprentice Wizard"])
        self.assertEqual(result["cards"][0]["keywords"], ["Spellcaster", "Genesis"])
        self.assertEqual(self.reg.search_cards(category="Spell")["total_matches"], 2)
        self.assertEqual(self.reg.search_cards(category="Site")["total_matches"], 0)

    def test_errata_filter(self):
        result = self.reg.search_cards(errata=True)
        self.assertEqual([c["name"] for c in result["cards"]], ["Witch"])
        self.assertTrue(result["cards"][0]["errata"])
        self.assertEqual(self.reg.search_cards(errata=False)["total_matches"], 1)

    def test_limit_reports_total(self):
        result = self.reg.search_cards(limit=1)
        self.assertEqual(result["total_matches"], 2)
        self.assertEqual(result["returned"], 1)

    def test_pre_v7_export_with_string_lists_is_normalised(self):
        legacy = copy.deepcopy(DATA)
        legacy["cards"][1]["elements"] = "Water, Air"
        legacy["cards"][1]["subtypes"] = "Mortal"
        for printing in legacy["printings"]:
            printing["set_number"] = printing.pop("set_code")
            printing["type_text"] = printing.pop("typeline")
        reg = Registry(legacy)
        self.assertEqual(reg.search_cards(element="air")["total_matches"], 2)
        self.assertEqual(reg.resolve_slug("004-witch-b-s")["set_code"], "001")


class SearchPrintingsTest(unittest.TestCase):
    def setUp(self):
        self.reg = Registry(copy.deepcopy(DATA))

    def test_product_filter_tolerates_spaces_underscores_and_case(self):
        data = copy.deepcopy(DATA)
        data["printings"][1]["product"] = "BoxTopper"
        reg = Registry(data)
        for spelling in ("Box Topper", "box_topper", "BoxTopper"):
            result = reg.search_printings(product=spelling)
            self.assertEqual([p["printing_id"] for p in result["printings"]], ["P000002"])
        self.assertEqual(result["distinct_cards"], 1)

    def test_filters_combine(self):
        result = self.reg.search_printings(card_set="Alpha", finish="Standard")
        self.assertEqual([p["printing_id"] for p in result["printings"]],
                         ["P000001", "P000003"])
        result = self.reg.search_printings(name="wizard", card_set="002")
        self.assertEqual([p["printing_id"] for p in result["printings"]], ["P000002"])
        self.assertEqual(result["printings"][0]["card_name"], "Apprentice Wizard")

    def test_size_filters_and_is_reported(self):
        data = copy.deepcopy(DATA)
        for p in data["printings"]:
            p["size"] = "Standard"
        data["printings"][1]["size"] = "Mini"
        reg = Registry(data)
        for spelling in ("mini", "Mini", " MINI "):
            result = reg.search_printings(size=spelling)
            self.assertEqual([p["printing_id"] for p in result["printings"]], ["P000002"])
        self.assertEqual(result["printings"][0]["size"], "Mini")
        self.assertEqual(reg.search_printings(size="standard")["total_matches"], 2)
        # An export from before schema 13 has no size: nothing matches, nothing breaks.
        self.assertEqual(self.reg.search_printings(size="mini")["total_matches"], 0)
        self.assertIsNone(self.reg.search_printings()["printings"][0]["size"])

    def test_a_set_code_is_a_label_not_a_number(self):
        self.assertEqual(self.reg.search_printings(card_set="2")["total_matches"], 0)
        self.assertEqual(self.reg.search_printings(card_set="002")["total_matches"], 1)

    def test_a_set_code_of_the_registrys_own_matches_by_code(self):
        data = copy.deepcopy(DATA)
        curio = next(p for p in data["printings"] if p["printing_id"] == "P000003")
        curio.update(set_code="CUR", set_name="Curios")
        reg = Registry(data)
        for spelling in ("CUR", "cur", "Curios"):
            result = reg.search_printings(card_set=spelling)
            self.assertEqual([p["printing_id"] for p in result["printings"]], ["P000003"])

    def test_counts_and_limit(self):
        result = self.reg.search_printings(limit=1)
        self.assertEqual(result["total_matches"], 3)
        self.assertEqual(result["distinct_cards"], 2)
        self.assertEqual(result["returned"], 1)


class SymbolTest(unittest.TestCase):
    def setUp(self):
        data = copy.deepcopy(DATA)
        data["header"]["schema_version"] = 14
        data["sets"] = [{"set_code": "001", "set_symbol": "alpha"},
                        {"set_code": "002", "set_symbol": "beta"}]
        for printing, mark in zip(data["printings"], ("team_covenant", "absent", None)):
            printing["set_symbol"] = mark
        self.reg = Registry(data)

    def test_set_defaults_and_printing_exceptions(self):
        self.assertEqual(self.reg.set_contents("Alpha")["set_symbol"], "alpha")
        self.assertEqual({s["set_code"]: s["set_symbol"] for s in self.reg.stats()["sets"]},
                         {"001": "alpha", "002": "beta"})
        prints = self.reg.get_card("C000001")["printings"]
        self.assertEqual([p["set_symbol"] for p in prints], ["team_covenant", "absent"])
        self.assertEqual(self.reg.get_printing("P000001")["set_symbol"], "team_covenant")
        self.assertEqual(self.reg.resolve_slug(prints[1]["slug"])["set_symbol"], "absent")
        self.assertIsNone(self.reg.get_printing("P000003")["set_symbol"])

    def test_filter_uses_printed_mark_independently_of_set(self):
        for spelling in ("team_covenant", "Team Covenant"):
            matches = self.reg.search_printings(card_set="001", set_symbol=spelling)["printings"]
            self.assertEqual([p["set_symbol"] for p in matches], ["team_covenant"])
        self.assertEqual(self.reg.search_printings(set_symbol="alpha")["total_matches"], 0)
        matches = self.reg.search_printings(set_symbol="absent")["printings"]
        self.assertEqual([p["printing_id"] for p in matches], ["P000002"])

    def test_before_schema_14_unknown_is_not_absent(self):
        reg = Registry(copy.deepcopy(DATA))
        self.assertIsNone(reg.set_contents("Alpha")["set_symbol"])
        self.assertIsNone(reg.get_printing("P000001")["set_symbol"])
        self.assertEqual(reg.search_printings(set_symbol="absent")["total_matches"], 0)


class SetContentsTest(unittest.TestCase):
    def test_distinct_cards_and_counts(self):
        # A set is addressable by name or by its official code.
        reg = Registry(copy.deepcopy(DATA))
        self.assertEqual(reg.set_contents("001"), reg.set_contents("Alpha"))
        result = reg.set_contents("Alpha")
        self.assertEqual(result["set_name"], "Alpha")
        self.assertEqual(result["distinct_cards"], 2)
        self.assertEqual(result["total_printings"], 2)
        self.assertEqual(result["set_code"], "001")
        # Ordered by name: the official data has no within-set serialisation.
        self.assertEqual([c["name"] for c in result["cards"]],
                         ["Apprentice Wizard", "Witch"])


class StatsTest(unittest.TestCase):
    def test_per_set_counts(self):
        stats = Registry(copy.deepcopy(DATA)).stats()
        self.assertEqual(stats["schema_version"], 7)
        by_code = {s["set_code"]: s for s in stats["sets"]}
        self.assertEqual(by_code["001"]["set_name"], "Alpha")
        self.assertEqual(by_code["001"]["released_at"], "2023-06-22")
        self.assertEqual(by_code["001"]["cards"], 2)
        self.assertEqual(by_code["001"]["printings"], 2)
        self.assertEqual(by_code["002"]["printings"], 1)


class _Response:
    def __init__(self, status=200, content=b"", headers=None):
        self.status_code = status
        self.content = content
        self.text = content.decode("utf-8")
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return json.loads(self.content)


class UserAgentTest(unittest.TestCase):
    def test_every_request_identifies_the_server(self):
        seen = {}

        class FakeRequests:
            @staticmethod
            def get(url, **kwargs):
                seen.update(url=url, **kwargs)
                return _Response(200, b"{}")

        with mock.patch.dict(sys.modules, {"requests": FakeRequests}):
            mcp_server._get("https://example.test/x", timeout=5)
        self.assertEqual(seen["headers"]["User-Agent"], mcp_server.USER_AGENT)
        self.assertIn("kairosarchive.net", mcp_server.USER_AGENT)
        self.assertEqual(seen["timeout"], 5)


class PublishedExportTest(unittest.TestCase):
    """The loader must serve the newest *verified release* - the domain's
    versions.json names it - cache the served bytes verbatim (so the cache
    revalidates against the published digest), fall back to the same
    release on GitHub, and degrade to a stale cache when offline."""

    TAG = "v3.1.0"
    # Deliberately not what json.dumps would produce: the trailing newline
    # and the spacing are what the real export has, and what a
    # re-serialising cache would lose.
    SERVED = b'{"header": {"schema_version": 9}, "cards": [],\n "printings": [], "slug_history": []}\n'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "cache" / "registry.json"
        self.calls = []
        self.online = True
        self.domain_up = True          # versions.json answers
        self.domain_serves = True      # the release root answers
        self.domain_bytes = None       # what the release root serves (default: SERVED)
        self.github_tag = self.TAG     # what releases/latest points at

    def tearDown(self):
        self.tmp.cleanup()

    def _digest(self):
        return hashlib.sha256(self.SERVED).hexdigest()

    def _fake_get(self, url, **kwargs):
        self.calls.append(url)
        if not self.online:
            raise ConnectionError("offline")
        root = f"{mcp_server.REGISTRY_BASE}/{self.TAG}"
        if url == mcp_server.VERSIONS_URL:
            if not self.domain_up:
                return _Response(503)
            doc = {"base_url": mcp_server.REGISTRY_BASE, "latest": {"v3": self.TAG},
                   "releases": [{"tag": self.TAG, "schema_version": 9,
                                 "released_at": "2026-09-14", "sha256": self._digest()}]}
            return _Response(200, json.dumps(doc).encode())
        if url == f"{root}/registry.json":
            if not self.domain_serves:
                return _Response(500)
            return _Response(200, self.domain_bytes or self.SERVED)
        if url == mcp_server.LATEST_RELEASE_URL:
            self.assertFalse(kwargs.get("allow_redirects", True))
            return _Response(302, headers={
                "Location": f"https://github.com/{mcp_server.REPO}/releases/tag/{self.github_tag}"})
        export = mcp_server.export_url(self.TAG)
        if url == export:
            return _Response(200, self.SERVED)
        if url == export + ".sha256":
            return _Response(200, f"{self._digest()}  registry.json\n".encode())
        return _Response(404)

    def _load(self):
        with mock.patch.object(mcp_server, "_get", self._fake_get):
            return mcp_server.load_published(self.cache)

    def _age_cache(self):
        old = time.time() - mcp_server.CACHE_TTL_SECONDS - 60
        os.utime(self.cache, (old, old))

    @property
    def domain_url(self):
        return f"{mcp_server.REGISTRY_BASE}/{self.TAG}/registry.json"

    def test_first_run_reads_the_domains_verified_release_and_caches_bytes_verbatim(self):
        data = self._load()
        self.assertEqual(data, self.SERVED)
        self.assertEqual(self.cache.read_bytes(), self.SERVED)
        self.assertEqual(self.calls, [mcp_server.VERSIONS_URL, self.domain_url])
        self.assertIn(f"/{self.TAG}/", self.calls[1])   # an immutable root, never an alias
        self.assertEqual(json.loads(data)["header"]["schema_version"], 9)

    def test_fresh_cache_is_served_without_any_request(self):
        self._load()
        self.calls.clear()
        self.assertEqual(self._load(), self.SERVED)
        self.assertEqual(self.calls, [])

    def test_expired_cache_matching_the_published_digest_is_revalidated_with_one_request(self):
        self._load()
        self._age_cache()
        self.calls.clear()
        self.assertEqual(self._load(), self.SERVED)
        self.assertEqual(self.calls, [mcp_server.VERSIONS_URL])
        # Revalidation refreshes the TTL so the next run is request-free.
        self.assertLess(time.time() - self.cache.stat().st_mtime, 60)

    def test_a_new_release_is_downloaded_from_its_own_root(self):
        self._load()
        self._age_cache()
        self.TAG = "v3.2.0"
        self.SERVED = b'{"header": {"schema_version": 9}, "cards": [1]}\n'
        self.calls.clear()
        self.assertEqual(self._load(), self.SERVED)
        self.assertEqual(self.calls, [mcp_server.VERSIONS_URL,
                                      f"{mcp_server.REGISTRY_BASE}/v3.2.0/registry.json"])
        self.assertEqual(self.cache.read_bytes(), self.SERVED)

    def test_domain_root_failure_falls_back_to_the_same_release_on_github(self):
        self.domain_serves = False
        self.github_tag = "v9.9.9"  # must not matter: the tag comes from versions.json
        self.assertEqual(self._load(), self.SERVED)
        self.assertEqual(self.calls, [mcp_server.VERSIONS_URL, self.domain_url,
                                      mcp_server.export_url(self.TAG) + ".sha256",
                                      mcp_server.export_url(self.TAG)])
        self.assertNotIn(mcp_server.LATEST_RELEASE_URL, self.calls)
        for url in self.calls:
            self.assertNotIn("/main/", url)

    def test_without_versions_json_the_newest_github_release_is_used(self):
        self.domain_up = False
        self.assertEqual(self._load(), self.SERVED)
        self.assertEqual(self.calls, [mcp_server.VERSIONS_URL, mcp_server.LATEST_RELEASE_URL,
                                      mcp_server.export_url(self.TAG) + ".sha256",
                                      mcp_server.export_url(self.TAG)])

    def test_bytes_that_do_not_match_the_digest_are_never_cached(self):
        self.domain_bytes = self.SERVED[:-10]  # a truncated transfer
        self.assertEqual(self._load(), self.SERVED)
        self.assertEqual(self.cache.read_bytes(), self.SERVED)
        self.assertIn(mcp_server.export_url(self.TAG), self.calls)  # came from GitHub

    def test_offline_serves_the_stale_cache(self):
        self._load()
        self._age_cache()
        self.online = False
        self.assertEqual(self._load(), self.SERVED)

    def test_offline_without_a_cache_raises(self):
        self.online = False
        with self.assertRaises(RuntimeError):
            self._load()

    def test_no_release_anywhere_is_an_error_not_a_fallback_to_main(self):
        self.domain_up = False

        def no_release(url, **kwargs):
            self.calls.append(url)
            if url == mcp_server.LATEST_RELEASE_URL:
                return _Response(302, headers={
                    "Location": f"https://github.com/{mcp_server.REPO}/releases"})
            return _Response(503)
        with mock.patch.object(mcp_server, "_get", no_release):
            with self.assertRaises(RuntimeError):
                mcp_server.load_published(self.cache)
        for url in self.calls:
            self.assertNotIn("/main/", url)


if __name__ == "__main__":
    unittest.main()
