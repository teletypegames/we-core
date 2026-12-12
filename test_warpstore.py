"""Tests of warpstore: the WECP envelope (api 8 and 9), the api 6 kind rename and the config migration."""

import json
import os
import tempfile
import unittest
from unittest import mock

import warpstore as ws


def entry(kind, path="/file/blessingofra/2.0.0/blessingofra-2.0.0.prg"):
    """A catalog entry with one release carrying one asset."""
    release = {"id": 1, "version": "2.0.0", "assets": [{"kind": kind, "path": path}]}
    return {"software": {"name": "blessingofra", "platform": "c64", "status": "released"},
            "latestRelease": release, "releases": [release]}


def envelope(api, softwares, **extra):
    """A `GET /api/software` answer as a WECP host of that api version sends it."""
    data = {"api": api, "page": 1, "perPage": 25, "total": len(softwares), "totalPages": 1,
            "nextPage": None, "softwares": softwares}
    data.update(extra)
    return data


class WecpEnvelopeTest(unittest.TestCase):
    """A store reads the catalog of an api 8 and an api 9 host alike: the envelope keeps its shape."""

    CFG = {"store": {"id": "test", "base_url": "https://example.org", "api": {"catalog": "/api/software"}},
           "behavior": {"timeout": 5}, "catalog": {"statuses": ["released"]},
           "platforms": {"c64": {"kind": "package", "ext": ""}}}

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cache = mock.patch.object(ws, "CATALOG_CACHE", os.path.join(self.dir.name, "catalog.json"))
        self.cache.start()

    def tearDown(self):
        self.cache.stop()
        self.dir.cleanup()

    def fetch(self, *pages):
        """`fetch_catalog` against a host answering with these envelopes, one per request."""
        bodies = iter(json.dumps(page).encode("utf-8") for page in pages)
        with mock.patch.object(ws, "http_get", side_effect=lambda cfg, url: (next(bodies), "application/json")):
            return ws.fetch_catalog(self.CFG)

    def survey(self, catalog):
        return ws.survey_catalog(self.CFG, catalog, lambda spec, sw: ("c64", {}),
                                 {"os": "linux", "arch": "x86_64"})

    def test_every_known_api_installs_the_same(self):
        for api in (8, 9):
            with self.subTest(api=api):
                catalog = self.fetch(envelope(api, [entry("package")]))
                self.assertEqual(catalog["api"], api)
                games, skipped, unavailable = self.survey(catalog)
                self.assertEqual([(g["name"], g["kind"]) for g in games], [("blessingofra", "package")])
                self.assertEqual((skipped, unavailable), ([], []))

    def test_api_9_pages_are_followed(self):
        catalog = self.fetch(envelope(9, [entry("package")], nextPage=2, totalPages=2),
                             envelope(9, [entry("package", "/file/other/1.0.0/other-1.0.0.prg")], page=2))
        self.assertEqual(len(catalog["softwares"]), 2)
        self.assertIsNone(catalog["nextPage"])


class ListingRuleTest(unittest.TestCase):
    """A store names an audience or passes opaque tag lists; it never counts on a status."""

    def cfg(self, **catalog):
        return {"catalog": catalog, "platforms": {"c64": {"kind": "package", "ext": ""}}}

    def survey(self, cfg, catalog):
        return ws.survey_catalog(cfg, catalog, lambda spec, sw: ("c64", {}), {"os": "linux", "arch": "x86_64"})

    def test_params_prefer_the_stores_own_lists_then_the_audience_then_the_old_statuses(self):
        self.assertEqual(ws.catalog_params(self.cfg(audience="clients", allow=["category:game"], deny=["status:demo"])),
                         {"allow": "category:game", "deny": "status:demo"})
        self.assertEqual(ws.catalog_params(self.cfg(audience="clients", allow=[], deny=[], statuses=["released"])),
                         {"audience": "clients"})
        self.assertEqual(ws.catalog_params(self.cfg(statuses=["released", "archived"])), {"status": "released,archived"})
        self.assertEqual(ws.catalog_params(self.cfg()), {})

    def test_api_12_leaves_the_status_to_the_server(self):
        dev = entry("package")
        dev["software"]["status"] = "development"
        bare = entry("package", "/file/other/1.0.0/other-1.0.0.prg")
        bare["software"]["name"] = "other"
        bare["software"]["status"] = None
        cfg = self.cfg(audience="clients", statuses=["released"])

        games, _, _ = self.survey(cfg, envelope(12, [dev, bare]))
        self.assertEqual(sorted(g["name"] for g in games), ["blessingofra", "other"])

        games, _, _ = self.survey(cfg, envelope(11, [dev, bare]))
        self.assertEqual(games, [])


class CanonicalKindTest(unittest.TestCase):
    """`cartridge` (api < 6) and `package` (api 6) are the same kind."""

    def test_cartridge_reads_as_package(self):
        self.assertEqual(ws.canonical_kind("cartridge"), "package")

    def test_other_kinds_pass_through(self):
        for kind in ("package", "linux_x64", "html", "", None):
            self.assertEqual(ws.canonical_kind(kind), kind)

    def test_pick_release_matches_either_name(self):
        for asset_kind in ("cartridge", "package"):
            for wanted in ("cartridge", "package", ["package"]):
                release, name, kind, _path = ws.pick_release(entry(asset_kind), wanted, "")
                self.assertIsNotNone(release, f"{asset_kind} asset, {wanted} wanted")
                self.assertEqual(name, "blessingofra-2.0.0.prg")
                self.assertEqual(kind, "package")

    def test_survey_installs_an_old_engines_cartridge(self):
        cfg = {"catalog": {}, "platforms": {"c64": {"kind": "package", "ext": ""}}}
        games, skipped, unavailable = ws.survey_catalog(
            cfg, {"softwares": [entry("cartridge")]}, lambda spec, sw: ("c64", {}),
            {"os": "linux", "arch": "x86_64"})
        self.assertEqual([g["kind"] for g in games], ["package"])
        self.assertEqual((skipped, unavailable), ([], []))


class ConfigMigrationTest(unittest.TestCase):
    """A box keeps its old config.json; loading it renames the kind once and saves it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "config.json")
        self.defaults = {"store": {"id": "test", "base_url": "https://example.org"},
                         "behavior": {}, "platforms": {}}

    def tearDown(self):
        self.dir.cleanup()

    def write(self, data):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def read(self):
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def test_renames_and_saves_back(self):
        self.write({"store": {"id": "test"}, "platforms": {
            "c64": {"system": "c64", "kind": "cartridge", "ext": ""},
            "tic80": {"kind": ["cartridge", "html"]},
            "ebitengine": {"kind": {"x86_64": "linux_x64", "*": "cartridge"}},
        }})
        cfg = ws.load_config(self.path, self.defaults)
        self.assertEqual(cfg["platforms"]["c64"]["kind"], "package")
        saved = self.read()["platforms"]
        self.assertEqual(saved["c64"], {"system": "c64", "kind": "package", "ext": ""})
        self.assertEqual(saved["tic80"]["kind"], ["package", "html"])
        self.assertEqual(saved["ebitengine"]["kind"], {"x86_64": "linux_x64", "*": "package"})

    def test_a_current_config_is_not_rewritten(self):
        self.write({"store": {"id": "test"}, "platforms": {"c64": {"kind": "package"}}})
        before = os.stat(self.path).st_mtime_ns
        with open(self.path, "rb") as fh:
            blob = fh.read()
        ws.load_config(self.path, self.defaults)
        with open(self.path, "rb") as fh:
            self.assertEqual(fh.read(), blob)
        self.assertEqual(os.stat(self.path).st_mtime_ns, before)

    def test_migration_reports_whether_it_changed(self):
        config = {"platforms": {"c64": {"kind": "cartridge"}, "love": {"kind": "linux_x64"}}}
        self.assertTrue(ws.migrate_config_kinds(config))
        self.assertFalse(ws.migrate_config_kinds(config))
        self.assertFalse(ws.migrate_config_kinds({}))


if __name__ == "__main__":
    unittest.main()
