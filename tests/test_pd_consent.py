import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.pd_consent import load_consent, parse_consent_manifest


class ConsentManifestTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.settings = SimpleNamespace(data_dir=Path(scratch.name), pd_consent_policy_sha256="")

    def write_manifest(self, geography):
        raw = json.dumps({"revision": "fixture", "document_sha256": "a" * 64, "scopes": {
            "openai_photo": {"name": "Fixture", **geography},
        }}).encode()
        (self.settings.data_dir / "pd-consent-policy.json").write_bytes(raw)
        return raw

    def test_explicit_and_legacy_country_lists_and_global_mode(self):
        for geography in ({"geography": "global"}, {"geography": "countries", "countries": ["DE"]},
                          {"countries": ["DE"]}):
            with self.subTest(geography=geography):
                raw = self.write_manifest(geography)
                self.assertIsNotNone(parse_consent_manifest(raw))

    def test_invalid_or_ambiguous_geographies_are_rejected_even_with_matching_pin(self):
        for geography in ({}, {"geography": "countries"}, {"countries": []}, {"countries": ["Global"]},
                          {"geography": "global", "countries": []}, {"geography": "global", "countries": ["DE"]},
                          {"geography": "regional", "countries": ["DE"]}, {"geography": None, "countries": ["DE"]}):
            with self.subTest(geography=geography):
                raw = self.write_manifest(geography)
                self.settings.pd_consent_policy_sha256 = hashlib.sha256(raw).hexdigest()
                self.assertIsNone(parse_consent_manifest(raw))
                self.assertIsNone(load_consent(self.settings))

    def test_offline_validation_does_not_replace_the_existing_runtime_pin(self):
        raw = self.write_manifest({"countries": ["DE"]})
        self.assertIsNotNone(parse_consent_manifest(raw))
        self.assertIsNone(load_consent(self.settings))
        self.settings.pd_consent_policy_sha256 = hashlib.sha256(raw).hexdigest()
        self.assertIsNotNone(load_consent(self.settings))
        updated = self.write_manifest({"geography": "global"})
        self.assertIsNotNone(parse_consent_manifest(updated))
        self.assertIsNone(load_consent(self.settings))
