"""Dual-mode Python vs Rust parity tests for Wave 20 Tier-2 units.

Covers the 4 Wave-20 domain units across 4 existing crates (zero new .pyd files):
1. ``sms-accounts-rs::desktop_read_batch``: ``_parse_mailbox_pool_text``,
   ``_access_token_probe_status_code``
2. ``sms-kernel-rs::proxy_screening``: ``aggregate_by_asn``
3. ``sms-payment-rs::batch_report_parse``: ``batch_counts``, ``matrix_summary``,
   ``sanitize_report_value``
4. ``sms-registration-rs::registration_funnel``: ``summarize_registration_funnel``,
   ``combine_registration_funnels``
"""

from __future__ import annotations

import logging
from collections import UserDict
from pathlib import Path

import pytest

from sms_tool.desktop import read as desktop_read
from sms_tool.payment import batch_report
from sms_tool.proxy import screening
from sms_tool.registration import funnel
from sms_tool.registration.state import RegistrationState


def test_desktop_read_parse_mailbox_pool_text_and_probe_parity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if desktop_read._NATIVE_DESKTOP_READ_BATCH is None:
        pytest.skip("sms_accounts_rs.desktop_read_batch native extension not built")

    long_ms = "M.C500_BAY.0.U.-" + "AbCdEf1234" * 10
    long_g = "1//0g" + "XyZw012345" * 5
    pool_text = (
        "# comment line\n"
        "\n"
        f"alice@outlook.com----pw1----{long_ms}----12345678-1234-1234-1234-123456789abc\n"
        f"bob@outlook.com----pw2----12345678-1234-1234-1234-123456789abc----{long_ms}\n"
        f"graph@hotmail.com---pw3---{long_ms}---at_tok\n"
        "sample-carol@icloud.com----https://otp.example.invalid/read/tok1----extra----2fa\n"
        "remail://dave@example.com---svc1---ord1---pid1\n"
        "smailr://eve@example.com---mbx_42\n"
        "cfworker://frank@example.com\n"
        "auto@edu.liziai.cloud\n"
        f"gmail://g1@gmail.com----cid----csec----{long_g}----gat\n"
        "gmail://g2@gmail.com----lpw----apw\n"
        "gmail://g3@gmail.com----apw_only\n"
        "gmail://g4@gmail.com---apw3---MySender\n"
        f"repaired@+tagoutlook.com---pw---{long_ms}\n"
        "rejected@hotmail.com---pw---<YOUR_REFRESH_TOKEN>\n"
        "shortwarn@hotmail.com---pw---short_tok_123456\n"
        "malformed_without_delim\n"
    )
    pool_file = tmp_path / "mixed_pool.txt"
    pool_file.write_text(pool_text, encoding="utf-8-sig")

    with caplog.at_level(logging.WARNING, logger="sms_tool.mailbox.parsers"):
        rust_rows = desktop_read._read_pool_lines(pool_file)
    rust_logs = [rec.getMessage() for rec in caplog.records]

    caplog.clear()
    monkeypatch.setattr(desktop_read, "_NATIVE_DESKTOP_READ_BATCH", None)
    with caplog.at_level(logging.WARNING, logger="sms_tool.mailbox.parsers"):
        py_rows = desktop_read._read_pool_lines(pool_file)
    py_logs = [rec.getMessage() for rec in caplog.records]

    assert rust_rows == py_rows
    assert rust_logs == py_logs
    assert len(rust_rows) == 14


def test_desktop_read_access_token_probe_status_code_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    if desktop_read._NATIVE_DESKTOP_READ_BATCH is None:
        pytest.skip("sms_accounts_rs.desktop_read_batch native extension not built")

    samples = [
        {},
        {
            "account_scan": {"token_probe": {"status_code": 401}, "updated_at": 100},
            "quota": {"last_result": {"status_code": 200}, "updated_at": 200},
        },
        {
            "account_scan": {"token_probe": {"status": "token_invalid"}, "updated_at": 200},
            "quota": {"last_result": {"status_code": 200}, "updated_at": 200},
        },
        {
            "token_probe": {"status_code": "200", "updated_at": "50.5"},
            "scan": {"token_probe": {"status_code": 403}, "updated_at": 40},
        },
        {"scan": {"token_probe": {"status_code": 429}}, "scan_updated_at": 300},
        {"quota": {"last_result": {"status": "TOKEN_INVALID"}, "updated_at": True}},
        {"account_scan": {"token_probe": {"status_code": "  200  "}, "updated_at": 0}},
    ]
    rust_out = [desktop_read._access_token_probe_status_code(s) for s in samples]
    monkeypatch.setattr(desktop_read, "_NATIVE_DESKTOP_READ_BATCH", None)
    py_out = [desktop_read._access_token_probe_status_code(s) for s in samples]
    assert rust_out == py_out


def test_proxy_screening_aggregate_by_asn_parity_and_rounding(monkeypatch: pytest.MonkeyPatch) -> None:
    if screening._NATIVE_AGGREGATE_BY_ASN is None:
        pytest.skip("sms_kernel_rs.proxy_screening.aggregate_by_asn not built")

    p_ok1 = screening.ScreeningPass(
        ok=True, ip="1.2.3.4", country="US", asn="AS7922", isp="Comcast", network_type="residential", latency_ms=80
    )
    p_ok2 = screening.ScreeningPass(
        ok=True, ip="1.2.3.4", country="US", asn="AS7922", isp="Comcast", network_type="residential", latency_ms=131
    )
    p_mob = screening.ScreeningPass(
        ok=True, ip="5.6.7.8", country="JP", asn="AS2516", isp="KDDI", network_type="mobile", latency_ms=45
    )
    p_fail = screening.ScreeningPass(
        ok=False, ip="5.6.7.9", country="JP", asn="AS2516", isp="KDDI", network_type="unknown", latency_ms=None
    )

    samples = [
        screening.ScreeningSample(
            0, "p0", "m0", p_ok1, p_ok2, True, "", "ok", "residential", "AS7922", "Comcast", "US", 80, 100, "US"
        ),
        screening.ScreeningSample(
            1, "p1", "m1", p_ok1, p_ok2, True, "", "ok", "residential", "AS7922", "Comcast", "US", 131, 91, "US"
        ),
        screening.ScreeningSample(
            2,
            "p2",
            "m2",
            p_ok1,
            p_ok2,
            False,
            "intel_insufficient",
            "low",
            "residential",
            "AS7922",
            "Other",
            "US",
            None,
            40,
            "",
        ),
        screening.ScreeningSample(
            3, "p3", "m3", p_mob, p_fail, False, "proxy_failed", "err", "mobile", "AS2516", "KDDI", "JP", 45, 0, "JP"
        ),
        screening.ScreeningSample(
            4,
            "p4",
            "m4",
            p_mob,
            p_mob,
            False,
            "country_mismatch",
            "mismatch",
            "mobile",
            "AS2516",
            "KDDI",
            "JP",
            65,
            70,
            "",
        ),
        screening.ScreeningSample(
            5, "p5", "m5", p_ok1, p_ok1, False, "proxy_failed", "err", "unknown", "", "", "", None, 0, ""
        ),
    ]

    rust_rows = screening.aggregate_by_asn(samples)
    monkeypatch.setattr(screening, "_NATIVE_AGGREGATE_BY_ASN", None)
    py_rows = screening.aggregate_by_asn(samples)
    assert rust_rows == py_rows

    # Verify banker's rounding (ties-to-even) on odd/tricky fractions
    monkeypatch.undo()
    p_diff = screening.ScreeningPass(
        ok=True, ip="9.9.9.9", country="US", asn="AS1", isp="ISP", network_type="residential"
    )
    for den in (3, 7, 8, 16, 40):
        for num in range(den + 1):
            frac_samples = [
                screening.ScreeningSample(
                    i,
                    "p",
                    "m",
                    p_ok1,
                    p_ok1 if i < num else p_diff,
                    True,
                    "",
                    "",
                    "residential",
                    "AS1",
                    "ISP",
                    "US",
                    10,
                    80,
                    "US",
                )
                for i in range(den)
            ]
            rs_rate = screening.aggregate_by_asn(frac_samples)[0]["stability_rate"]
            assert rs_rate == round(num / den * 100, 1)


def test_batch_report_counts_matrix_and_sanitize_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    if batch_report._NATIVE_BATCH_COUNTS is None:
        pytest.skip("sms_payment_rs.batch_report_parse Wave-20 functions not built")

    rows = [
        {
            "ok": True,
            "probed": True,
            "refreshed": True,
            "authenticated": True,
            "eligible": True,
            "capability_probed": True,
            "classification": "eligible",
            "attempted": True,
            "decision": "ready_with_qr",
            "url": "https://PAYMENT.MOMO.VN/pay/123",
            "matrix_cell": "cell_a",
            "registration_country": "VN",
            "email": "secret@example.com",
            "access_token": "tok_secret",
            "token_hash": "abc123",
            "stage_proxy": "http://u:p@h:8080",
            "note": "Bearer eyJhbGciOiJIUzI1NiJ9.aaa.bbb",
        },
        {
            "ok": False,
            "probed": True,
            "eligible": 1,  # NOT strict True!
            "capability_probed": True,
            "classification": "unknown",
            "decision": "CARD_ONLY_FULL_PRICE",
            "auth": {"terminal": True},
            "terminal_state": "TIMED_OUT",
            "requires_reconciliation": True,
            "retryable": 1,  # NOT strict True!
            "matrix_cell": "cell_b",
            "registration_country": "",
        },
        {
            "ok": False,
            "decision": "account_trial_ineligible",
            "status": "canceled",
            "retryable": True,
            "matrix_cell": "cell_a",
            "registration_country": "US",
        },
        {
            "ok": False,
            "decision": "approve_blocked",
            "state": "outcome_unknown",
            "matrix_cell": None,
        },
        {
            "ok": True,
            "decision": "approve_ready",
            "url_present": True,
            "matrix_cell": "",
        },
    ]
    report_value = {
        "results": rows,
        "refresh_token": "rt_drop",
        "authorization_status": "queued",
        "proxy_affinity": {"session_id": "keep-sid"},
        "client_secret": "hide-me",
        "empty_secret": "",
        "none_secret": None,
        "err": ValueError("Bearer secret_exc_tok"),
        "tup": ("Bearer secret_tup_tok", 123, True, None),
        "custom_map": UserDict({"api_key": "k1", "ok": True}),
    }

    rs_counts = batch_report.batch_counts(rows, len(rows))
    rs_matrix_cells = batch_report.matrix_summary(rows, [{"name": "cell_a"}, {"name": ""}])
    rs_matrix_empty = batch_report.matrix_summary(rows, [])
    rs_sanitized = batch_report.sanitize_report_value(report_value)

    monkeypatch.setattr(batch_report, "_NATIVE_BATCH_COUNTS", None)
    monkeypatch.setattr(batch_report, "_NATIVE_MATRIX_SUMMARY", None)
    monkeypatch.setattr(batch_report, "_NATIVE_SANITIZE_REPORT_VALUE", None)

    assert rs_counts == batch_report.batch_counts(rows, len(rows))
    assert rs_matrix_cells == batch_report.matrix_summary(rows, [{"name": "cell_a"}, {"name": ""}])
    assert rs_matrix_empty == batch_report.matrix_summary(rows, [])
    assert rs_sanitized == batch_report.sanitize_report_value(report_value)


def test_registration_funnel_summarize_and_combine_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    if funnel._NATIVE_SUMMARIZE_REGISTRATION_FUNNEL is None:
        pytest.skip("sms_registration_rs.registration_funnel not built")

    round1_rows = [
        {
            "success": True,
            "device_id": "d1",
            "auth_fingerprint_profile": "Chrome146",
            "identity_context": {"device_id": "d1", "fingerprint_key": "chrome146"},
            "proxy_audit": {
                "expected_country": "us",
                "actual_country": "US",
                "edge_challenge_hits": "3",
                "edge_challenge_unknown": "bad",
                "edge_challenge_rotations": 1,
                "edge_challenge_rotate_failed": -2,
            },
            "device_identity": {"reused": True, "seeded": "EMAIL"},
        },
        {
            "success": False,
            "failure_class": "network",
            "registration_machine": {
                "history": [
                    {"state": RegistrationState.AUTH_FLOW},
                    {"state": "email_otp_wait"},
                    {"state": "failed"},
                ]
            },
            "proxy_audit": {"expected_country": "US", "actual_country": "JP", "edge_challenge_hits": 1},
            "device_identity": {"reused": False, "seeded": "random"},
        },
        {
            "success": False,
            "error": "user_already_exists",
            "failure_class": "not_in_allowlist",
            "registration_machine": {"history": [{"state": "secret_stage"}]},
            "device_identity": {"reused": 1},  # NOT strict bool -> unknown!
        },
        None,
    ]
    promo1 = {
        "total": 2,
        "success": 1,
        "trial_eligible": 1,
        "unauthorized": 1,
        "transport_failed": 0,
        "results": [
            {"probe": {"proxy_source": "operation_pool"}},
            {"probe": {"proxy_source": "unlisted"}},
            "not-a-mapping",
        ],
    }
    round2_rows = [UserDict({"success": True, "device_identity": UserDict({"reused": False, "seeded": "email"})})]

    rs_f1 = funnel.summarize_registration_funnel(round1_rows, attempted=6, promotion=promo1)
    rs_f2 = funnel.summarize_registration_funnel(round2_rows, attempted=1)
    rs_comb = funnel.combine_registration_funnels([rs_f1, rs_f2])
    rs_comb_empty = funnel.combine_registration_funnels([])

    monkeypatch.setattr(funnel, "_NATIVE_SUMMARIZE_REGISTRATION_FUNNEL", None)
    monkeypatch.setattr(funnel, "_NATIVE_COMBINE_REGISTRATION_FUNNELS", None)

    py_f1 = funnel.summarize_registration_funnel(round1_rows, attempted=6, promotion=promo1)
    py_f2 = funnel.summarize_registration_funnel(round2_rows, attempted=1)
    py_comb = funnel.combine_registration_funnels([py_f1, py_f2])
    py_comb_empty = funnel.combine_registration_funnels([])

    assert rs_f1 == py_f1
    assert rs_f2 == py_f2
    assert rs_comb == py_comb
    assert rs_comb_empty == py_comb_empty


def test_registration_funnel_browser_fingerprint_profile_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    if funnel._NATIVE_SUMMARIZE_REGISTRATION_FUNNEL is None:
        pytest.skip("sms_registration_rs.registration_funnel not built")

    rows = [
        {
            "success": True,
            "device_id": "d1",
            "auth_fingerprint_profile": "desktop-1800x1169-hw10",
            "identity_context": {
                "device_id": "d1",
                "fingerprint_key": "firefox147",
                "browser_fingerprint_profile": "desktop-1800x1169-hw10",
            },
        }
    ]
    rs = funnel.summarize_registration_funnel(rows, attempted=1)
    monkeypatch.setattr(funnel, "_NATIVE_SUMMARIZE_REGISTRATION_FUNNEL", None)
    py = funnel.summarize_registration_funnel(rows, attempted=1)
    assert rs == py
    assert rs["fingerprint_consistency"] == {"matched": 1}
