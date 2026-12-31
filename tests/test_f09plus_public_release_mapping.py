"""The maintenance candidate keeps the previous public label in the lineage."""
import json
from pathlib import Path

from ducky.version import FULL_VERSION, LINEAGE, PUBLIC_RELEASE_VERSION, SERVICE_VERSION


def test_maintenance_candidate_maps_to_f09plusplus_and_preserves_f09plus():
    assert SERVICE_VERSION == "0.10.1"
    assert FULL_VERSION == "f0.10.1"
    assert PUBLIC_RELEASE_VERSION == "f0.10"
    assert LINEAGE[0][:3] == (SERVICE_VERSION, "", PUBLIC_RELEASE_VERSION)
    assert LINEAGE[1][:3] == ("0.10.0", "", "f0.10")
    assert LINEAGE[2][:3] == ("0.9.5", "", "f0.9+++")
    assert LINEAGE[3][:3] == ("0.9.4", "", "f0.9+++")
    root = Path(__file__).resolve().parents[1]
    for adapter in ("pi", "openchamber"):
        package = root / "integrations" / adapter / "package.json"
        assert json.loads(package.read_text(encoding="utf-8"))["version"] == SERVICE_VERSION
