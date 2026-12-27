"""Regression tests for remaining Camoufox -> Camoucat migration gaps (issue #36)."""

from pathlib import Path

from sms_tool.kernel.driver_env import driver_config
from sms_tool.registration_drivers.external_sessions.profiles import (
    _inject_browser_profile,
    _inject_screen_size,
)

ROOT = Path(__file__).resolve().parents[2]


def test_driver_config_merges_partial_canonical_and_legacy_sections():
    config = {
        "registration": {
            "drivers": {
                "camoufox": {"humanize": False, "locale": "en-GB", "max_width": 1366},
                "camoucat": {"max_width": 1440},
            }
        }
    }
    resolved = dict(driver_config(config, "camoucat"))
    # Canonical key wins on conflict; non-conflicting legacy keys survive.
    assert resolved["max_width"] == 1440
    assert resolved["humanize"] is False
    assert resolved["locale"] == "en-GB"


def test_driver_config_legacy_only_keeps_exact_shape():
    config = {"registration": {"drivers": {"camoufox": {"humanize": False, "max_width": 1366}}}}
    assert dict(driver_config(config, "camoucat")) == {"humanize": False, "max_width": 1366}


def test_inject_screen_size_preserves_legacy_camoufox_fields_instead_of_stranding_them():
    config = {
        "registration": {
            "drivers": {
                "camoufox": {
                    "humanize": False,
                    "locale": "de-DE",
                    "user_data_dir": "profiles/custom",
                }
            }
        }
    }
    updated = _inject_screen_size(config, "camoucat", (1600, 1000))
    drivers = updated["registration"]["drivers"]
    assert drivers["camoucat"]["max_width"] == 1600
    assert drivers["camoucat"]["max_height"] == 1000
    assert drivers["camoucat"]["humanize"] is False
    assert drivers["camoucat"]["locale"] == "de-DE"
    assert drivers["camoucat"]["user_data_dir"] == "profiles/custom"
    assert "camoufox" not in drivers
    # Input config is not mutated in place.
    assert "camoucat" not in config["registration"]["drivers"]


def test_inject_browser_profile_merges_legacy_section():
    config = {"registration": {"drivers": {"camoufox": {"humanize": False}}}}
    updated = _inject_browser_profile(
        config,
        "camoucat",
        {"profile_id": "acc-1"},
    )
    # persist_profile_per_account is False by default -> untouched.
    assert "camoucat" not in updated["registration"]["drivers"]

    config["registration"]["drivers"]["camoufox"]["persist_profile_per_account"] = True
    updated = _inject_browser_profile(config, "camoucat", {"profile_id": "acc-1"})
    camoucat = updated["registration"]["drivers"]["camoucat"]
    assert camoucat["humanize"] is False
    assert "camoucat" in camoucat["user_data_dir"].replace("\\", "/")
    assert "camoufox" not in updated["registration"]["drivers"]


def test_wpf_settings_migration_merges_legacy_fields_and_normalizes_driver_value():
    cs = (ROOT / "SmsWorkbench/Services/SettingsService.cs").read_text(encoding="utf-8")
    needle = 'SetPath(root, "registration.driver", "'
    assert needle + 'camoufox")' not in cs
    assert needle + 'camoucat")' in cs
    assert "current[entry.Key]" in cs
    assert 'drivers.Remove("camoufox")' in cs
