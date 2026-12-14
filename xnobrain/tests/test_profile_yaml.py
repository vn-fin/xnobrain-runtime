"""Behavior of the shared, safe agent profile readers."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from xnobrain.integrations.agent_profiles import AgentProfilesMixin
from xnobrain.integrations.extension_policy import read_config
from xnobrain.integrations.hermes_support import AgentAPIError
from xnobrain.integrations.profile_yaml import load_profile_yaml


class ProfileYamlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.profile = Path(temp.name)
        self.config = self.profile / "config.yaml"
        self.readers = (AgentProfilesMixin()._read_config, read_config)

    def test_mutable_profiles_are_reread(self):
        for text in (
            "",
            "name: Trợ lý\nplugins:\n  enabled: [one, two]\n",
            "defaults: &base\n  enabled: true\nmcp_servers:\n  team:\n    <<: *base\n",
            "mcp_servers: {}\n",
        ):
            self.config.write_text(text)
            for read in self.readers:
                self.assertEqual(read(self.profile), yaml.safe_load(text) or {})

    def test_pure_python_installation(self):
        with patch.object(yaml, "CSafeLoader", None, create=True):
            self.assertEqual(load_profile_yaml("enabled: true"), {"enabled": True})

    def test_scanner_compatibility(self):
        with patch.object(yaml, "CSafeLoader", side_effect=yaml.YAMLError, create=True):
            self.assertEqual(load_profile_yaml("enabled: false"), {"enabled": False})

    def test_bad_documents_keep_each_readers_error_contract(self):
        for text in ("name: [", "name: \tinvalid", "name: !!python/tuple [1, 2]"):
            with self.subTest(text=text):
                self.config.write_text(text)
                with self.assertRaises(yaml.YAMLError):
                    AgentProfilesMixin()._read_config(self.profile)
                with self.assertRaises(AgentAPIError) as error:
                    read_config(self.profile)
                self.assertEqual(error.exception.code, "invalid_agent_config")
                self.assertEqual(error.exception.status, 503)
