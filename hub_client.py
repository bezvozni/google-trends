"""Use the existing shared VPN Hub SDK; never copy its state or service."""
import importlib.util
import os
from pathlib import Path

CANONICAL_HUB_ROOT = Path(r'<PC>/earnings\antibot_bypass\vpn_hub')
LEGACY_HUB_ROOT = Path(r'<PC>/earnings\vpn_hub')


def sdk_root():
    override = os.environ.get('TRENDS_HUB_ROOT')
    if override is not None:
        return Path(override)
    if (CANONICAL_HUB_ROOT / 'client.py').is_file():
        return CANONICAL_HUB_ROOT
    return LEGACY_HUB_ROOT


HUB_ROOT = sdk_root()
source = HUB_ROOT / 'client.py'
if not source.is_file():
    raise RuntimeError(f'VPN Hub SDK not found: {source}')
spec = importlib.util.spec_from_file_location('trends_shared_hub_client', source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
VPNHubClient = module.VPNHubClient

VPNHubMaintenanceTimeout = module.VPNHubMaintenanceTimeout
