"""Offline coverage for ``sms_tool.doctor`` probes and report formatting.

Every network/filesystem-dependent probe is patched or fed a tmp directory:
no live services, no real proxy credentials.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

from sms_tool import doctor


def test_check_shapes_a_row() -> None:
    assert doctor._check("x", "ok", "d", "h") == {"name": "x", "status": "ok", "detail": "d", "hint": "h"}


def test_probe_python_reports_ok_on_supported_runtime() -> None:
    assert doctor._probe_python()["status"] == "ok"


def test_probe_sentinel_runtime_reports_ok_and_fail(monkeypatch) -> None:
    import sms_tool.sentinel.selfcheck as sc

    monkeypatch.setattr(sc, "run_selfcheck", lambda: {"ok": True, "bundle": "b", "native": "n", "mint": "m"})
    assert doctor._probe_sentinel_runtime()["status"] == "ok"
    monkeypatch.setattr(sc, "run_selfcheck", lambda: {"ok": False, "bundle": "b", "native": "missing", "mint": "-"})
    assert doctor._probe_sentinel_runtime()["status"] == "fail"


def test_probe_playwright_handles_missing_package_and_browsers(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None)
    assert doctor._probe_playwright()["status"] == "fail"

    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: SimpleNamespace())
    monkeypatch.setattr(doctor, "_distribution_version", lambda name: "1.60.0")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "empty"))
    row = doctor._probe_playwright()
    assert row["status"] == "fail" and "chromium not found" in row["detail"]

    browsers = tmp_path / "browsers"
    (browsers / "chromium-1234").mkdir(parents=True)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    assert doctor._probe_playwright()["status"] == "ok"


def test_default_browsers_dir_and_distribution_version(monkeypatch) -> None:
    monkeypatch.setattr(doctor.os, "name", "nt")
    monkeypatch.setenv("LOCALAPPDATA", "C:\\Users\\x\\AppData\\Local")
    assert "ms-playwright" in str(doctor._default_browsers_dir())

    import importlib.metadata

    def raise_missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(doctor.importlib.metadata, "version", raise_missing)
    assert doctor._distribution_version("not-installed") == ""


def test_probe_curl_cffi_versions_and_bounds(monkeypatch) -> None:
    lo, _hi = doctor._curl_cffi_bounds()
    assert doctor._curl_cffi_version_ok(f"0.{lo}.0") is True
    assert doctor._curl_cffi_version_ok("0.0.1") is False
    assert doctor._curl_cffi_version_ok("") is False
    assert doctor._curl_cffi_version_ok("bad") is False

    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: None)
    assert doctor._probe_curl_cffi()["status"] == "fail"

    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: SimpleNamespace())
    monkeypatch.setattr(doctor, "_distribution_version", lambda name: f"0.{lo}.0")
    assert doctor._probe_curl_cffi()["status"] == "ok"

    monkeypatch.setattr(doctor, "_distribution_version", lambda name: "0.1.0")
    row = doctor._probe_curl_cffi()
    assert row["status"] == "fail" and doctor._newest_chrome_profile().startswith("chrome")


def test_probe_import_presence_and_requirement_levels(monkeypatch) -> None:
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: SimpleNamespace())
    monkeypatch.setattr(doctor, "_distribution_version", lambda name: "2.0")
    assert doctor._probe_import("x", "x", "purpose", required=True)["detail"] == "installed (2.0)"

    def raise_value_error(name):
        raise ValueError("boom")

    monkeypatch.setattr(doctor.importlib.util, "find_spec", raise_value_error)
    assert doctor._probe_import("x", "x", "TOTP", required=False)["status"] == "warn"
    assert doctor._probe_import("x", "x", "TOTP", required=True)["status"] == "fail"


def test_phone_provider_helpers_and_collision_paths(monkeypatch) -> None:
    import sms_tool.phone.reuse as reuse

    monkeypatch.setattr(
        reuse,
        "provider_key_status",
        lambda section: [
            {"provider": "smsbower", "selected": True, "configured": True, "origin": "env", "endpoint": "https://sb"}
        ],
    )
    assert len(doctor._phone_provider_rows({})) == 1
    monkeypatch.setattr(reuse, "missing_key_hint", lambda provider: f"set {provider} key")
    assert doctor._missing_key_hint("smsbower") == "set smsbower key"

    monkeypatch.setattr(reuse, "provider_key_collisions", lambda section: [])
    assert doctor._check_phone_providers({"phone_reuse": {}})["status"] == "ok"

    monkeypatch.setattr(
        reuse,
        "provider_key_status",
        lambda section: [
            {
                "provider": "smsbower",
                "selected": True,
                "configured": False,
                "origin": "missing",
                "endpoint": "https://sb",
            }
        ],
    )
    assert doctor._check_phone_providers({})["status"] == "warn"

    monkeypatch.setattr(reuse, "provider_key_collisions", lambda section: ["smsbower", "smsbower_alt"])
    collision = doctor._check_phone_providers({})
    assert (
        collision["status"] == "warn"
        and "sharing one api_key" in collision["detail"]
        and "has no key" in collision["detail"]
    )

    def boom(section):
        raise RuntimeError("boom")

    monkeypatch.setattr(reuse, "provider_key_status", boom)
    assert doctor._phone_provider_rows({}) == []
    assert doctor._check_phone_providers({})["status"] == "warn"
    monkeypatch.setattr(reuse, "provider_key_collisions", boom)
    assert doctor._phone_key_collisions({}) == []


def test_probe_config_shards_proxy_and_mailbox_sources(tmp_path) -> None:
    rows = doctor._probe_config({}, str(tmp_path))
    assert any(r["name"] == "config_shards" and r["status"] == "warn" for r in rows)

    from sms_tool.doctor import SHARD_FILES

    for filename in SHARD_FILES.values():
        (tmp_path / filename).write_text(json.dumps({}), encoding="utf-8")
    rows = doctor._probe_config(
        {
            "proxy": {"default": "http://127.0.0.1:8080"},
            "email_registration": {"remail": {"enabled": True, "api_key": "k"}, "cfworker_url": "https://cf"},
        },
        str(tmp_path),
    )
    by_name = {r["name"]: r for r in rows}
    assert by_name["config_shards"]["status"] == "ok"
    assert by_name["config_source"]["status"] == "ok"
    assert by_name["config_proxy"]["status"] == "ok"
    assert "remail" in by_name["config_mailbox"]["detail"] and "cfworker" in by_name["config_mailbox"]["detail"]

    package_dir = os.path.dirname(os.path.abspath(doctor.__file__))
    bundled = os.path.join(package_dir, "config.json")
    fallback_rows = doctor._probe_config({}, bundled)
    assert any(r["name"] == "config_source" and r["status"] == "warn" for r in fallback_rows)


def test_run_doctor_injected_probes_order_and_error_handling() -> None:
    def crash() -> dict:
        raise RuntimeError("crash")

    report = doctor.run_doctor(
        {},
        "",
        probes={"python": lambda: doctor._check("python", "ok", "3.12"), "playwright": crash},
    )
    names = [r["name"] for r in report["checks"]]
    assert names[:2] == ["python", "playwright"]
    assert report["checks"][1]["detail"].startswith("probe failed: RuntimeError")
    assert report["failed"] == 0


def test_run_doctor_reads_unread_keys_when_probe_warns(monkeypatch) -> None:
    import sms_tool.config.usage as usage

    monkeypatch.setattr(
        usage,
        "cached_unread_config_keys",
        lambda: [SimpleNamespace(path="a.b", shards=("payment.json",), in_example=False)],
    )
    report = doctor.run_doctor(
        {}, probes={"config_unread_keys": lambda: doctor._check("config_unread_keys", "warn", "1")}
    )
    assert report["unread_config_keys"] == [{"path": "a.b", "shards": ["payment.json"], "in_example": False}]

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(usage, "cached_unread_config_keys", boom)
    assert doctor.unread_config_keys_safe() == []


def test_print_doctor_report_formats_both_outcomes(capsys) -> None:
    doctor.print_doctor_report(
        {
            "ok": True,
            "failed": 0,
            "warned": 0,
            "checks": [
                {"name": "a", "status": "ok", "detail": "d", "hint": "h"},
                {"name": "b", "status": "weird", "detail": ""},
            ],
        }
    )
    out = capsys.readouterr().out
    assert "doctor: 0 failed, 0 warning(s)" in out and "[ ?? ] b" in out and "environment ready" in out

    doctor.print_doctor_report(
        {
            "ok": False,
            "failed": 1,
            "warned": 0,
            "checks": [{"name": "c", "status": "fail", "detail": "bad", "hint": ""}],
        }
    )
    assert "fix the [FAIL] items" in capsys.readouterr().out
