import unittest
import earnings_path
from pathlib import Path
from session_provider import VPNHubClient, VPNHubMaintenanceTimeout


class PublicAPITests(unittest.TestCase):
    def test_single_workspace_root(self):
        self.assertEqual(earnings_path.EARNINGS_ROOT, Path(__file__).resolve().parent.parent)

    def test_public_transport_exports(self):
        self.assertTrue(callable(VPNHubClient))
        self.assertTrue(issubclass(VPNHubMaintenanceTimeout, TimeoutError))

    def test_no_legacy_loader(self):
        self.assertFalse(Path(__file__).with_name('hub_client.py').exists())
