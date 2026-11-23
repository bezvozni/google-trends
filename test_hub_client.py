import os
import unittest
from pathlib import Path
from unittest.mock import patch
import hub_client as h


class SDKLocationTests(unittest.TestCase):
    def test_canonical_sdk_preferred(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, 'is_file', return_value=True):
            self.assertEqual(h.sdk_root(), h.CANONICAL_HUB_ROOT)

    def test_legacy_used_before_move(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, 'is_file', return_value=False):
            self.assertEqual(h.sdk_root(), h.LEGACY_HUB_ROOT)

    def test_override_is_authoritative_even_if_missing(self):
        with patch.dict(os.environ, {'TRENDS_HUB_ROOT': 'explicit-sdk'}), patch.object(Path, 'is_file') as exists:
            self.assertEqual(h.sdk_root(), Path('explicit-sdk'))
            exists.assert_not_called()
