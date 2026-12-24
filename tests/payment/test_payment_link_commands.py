"""CLI boundary tests for ``sms_tool.commands.payment_links``.

The file was the worst-covered module in the package (36.7%, 158 statements)
after the UPI re-registration added the ``--generate-upi-qr`` wiring: only the
happy path was driven, and only from the live canary. These tests pin what the
CLI actually forwards -- the option set, the account identity, the exit codes --
with every external effect patched out (no network, no disk, no config file).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sms_tool.commands import payment_links as pl


def _ctx(runtime_config: dict | None = None):
    """Minimal command context: every hook returns fixed values and records calls."""
    calls: dict = {"stage_args": [], "promotion": [], "countries": []}

    def payment_stage_args(args, method):
        calls["stage_args"].append(method)
        return ("p", "cp", "pp", "ap")

    def promotion_proxy_arg(args, method):
        calls["promotion"].append(method)
        return "promo-proxy"

    def stage_country_overrides(args):
        calls["countries"].append(True)
        return {"checkout": "IN"}

    ctx = pl.PaymentLinkCommandContext(
        payment_stage_args=payment_stage_args,
        promotion_proxy_arg=promotion_proxy_arg,
        stage_country_overrides=stage_country_overrides,
        runtime_config=runtime_config or {"chatgpt": {}, "upi": {}, "paypal": {}},
    )
    return ctx, calls


def _args(**kwargs):
    base = {
        "at": "at-test",
        "target_country": None,
        "checkout_country": None,
        "payment_country": None,
        "no_require_zero": False,
        "require_ba_token": False,
        "paypal_generation_type": None,
        "device_id": None,
        "session_token": None,
        "wait_paid": False,
        "paid_timeout": 900.0,
        "require_server_upi_mandate": False,
        "qr_path": None,
        "email": None,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


# ── helpers ─────────────────────────────────────────────────────────────────


def test_clamped_int_tolerates_garbage():
    assert pl._clamped_int("7") == 7
    assert pl._clamped_int(-3) == 0
    assert pl._clamped_int(None) == 0
    assert pl._clamped_int("not-a-number") == 0


def test_upi_stored_auth_context_needs_an_email_and_a_stored_row():
    assert pl._upi_stored_auth_context(_args(email=None)) is None
    assert pl._upi_stored_auth_context(_args(email="  ")) is None

    from unittest.mock import patch

    with patch("sms_tool.store.accounts.get_account_payload", return_value={}):
        assert pl._upi_stored_auth_context(_args(email="a@b.c")) is None
    with patch("sms_tool.store.accounts.get_account_payload", return_value={"email": "a@b.c"}):
        assert pl._upi_stored_auth_context(_args(email="a@b.c")) is None
    with patch(
        "sms_tool.store.accounts.get_account_payload",
        return_value={"device_id": "did-1", "cookie_header": "oai-did=did-1; x=1"},
    ):
        context = pl._upi_stored_auth_context(_args(email="a@b.c"))
    assert context == {"device_id": "did-1", "oai_did": "did-1", "cookie_header": "oai-did=did-1; x=1"}


def test_reverse_pay_adapter_and_paypal_link_factory_resolve_lazily():
    from sms_tool.paypal import reverse

    assert pl._reverse_pay_adapter() is reverse.try_reverse_pay

    from unittest.mock import patch

    with patch.object(pl, "generate_payment_link", return_value={"ok": True}) as generate:
        assert pl._paypal_link_factory("at", proxy="p", target_country="US") == {"ok": True}
    generate.assert_called_once_with("at", proxy="p", payment_method="paypal", target_country="US")


# ── generate_upi_qr ─────────────────────────────────────────────────────────


def test_generate_upi_qr_requires_an_access_token(capsys):
    ctx, _ = _ctx()
    with pytest.raises(SystemExit) as exc:
        pl.generate_upi_qr(_args(at=""), ctx)
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["error"].startswith("missing --at")


def test_generate_upi_qr_forwards_the_upi_option_set(capsys):
    from unittest.mock import patch

    ctx, calls = _ctx({"chatgpt": {}, "upi": {"checkout_country": "in", "payment_country": "in"}})
    args = _args(
        device_id="did-9",
        session_token="st-9",
        wait_paid=True,
        paid_timeout=12.5,
        require_server_upi_mandate=True,
        checkout_country="in",
    )
    with (
        patch.object(pl, "generate_payment_link", return_value={"ok": True, "url": "x"}) as generate,
        patch.object(pl, "_upi_stored_auth_context", return_value=None),
    ):
        pl.generate_upi_qr(args, ctx)

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert calls["stage_args"] == ["upi"]
    forwarded = generate.call_args.kwargs
    assert forwarded["payment_method"] == "upi"
    assert forwarded["checkout_country"] == "IN"
    assert forwarded["payment_country"] == "IN"
    assert forwarded["device_id"] == "did-9"
    assert forwarded["session_token"] == "st-9"
    assert forwarded["wait_paid"] is True
    assert forwarded["paid_timeout"] == 12.5
    assert forwarded["require_server_upi_mandate"] is True
    assert forwarded["require_zero"] is True


def test_generate_upi_qr_uses_the_stored_account_identity_when_email_is_given(capsys):
    from unittest.mock import patch

    ctx, _ = _ctx()
    args = _args(email="pool@example.com")
    stored = {"device_id": "did-pool", "oai_did": "did-pool", "cookie_header": "oai-did=did-pool"}
    with (
        patch.object(pl, "_upi_stored_auth_context", return_value=stored) as helper,
        patch.object(pl, "generate_payment_link", return_value={"ok": True}) as generate,
    ):
        pl.generate_upi_qr(args, ctx)
    helper.assert_called_once_with(args)
    assert generate.call_args.kwargs["auth_context"] == stored


def test_generate_upi_qr_exits_3_on_a_failed_result(capsys):
    from unittest.mock import patch

    ctx, _ = _ctx()
    with (
        patch.object(pl, "_upi_stored_auth_context", return_value=None),
        patch.object(pl, "generate_payment_link", return_value={"ok": False, "error": "nope"}),
    ):
        with pytest.raises(SystemExit) as exc:
            pl.generate_upi_qr(_args(), ctx)
    assert exc.value.code == 3
    assert json.loads(capsys.readouterr().out)["error"] == "nope"


# ── generate_ba_link ────────────────────────────────────────────────────────


def test_generate_ba_link_requires_an_access_token(capsys):
    ctx, _ = _ctx()
    with pytest.raises(SystemExit) as exc:
        pl.generate_ba_link(_args(at=""), ctx)
    assert exc.value.code == 1


def test_generate_ba_link_forwards_paypal_routing(capsys):
    from unittest.mock import patch

    ctx, calls = _ctx({"chatgpt": {}, "paypal": {"billing_regions": ["US"], "target_country": "us"}})
    args = _args(require_ba_token=True, paypal_generation_type="paypal_direct")
    with patch.object(pl, "generate_payment_link", return_value={"ok": True}) as generate:
        pl.generate_ba_link(args, ctx)
    forwarded = generate.call_args.kwargs
    assert forwarded["payment_method"] == "paypal"
    assert forwarded["target_country"] == "US"
    assert forwarded["checkout_country"] == "US"
    assert forwarded["require_ba_token"] is True
    assert forwarded["paypal_generation_type"] == "paypal_direct"
    assert forwarded["promotion_proxy"] == "promo-proxy"
    assert forwarded["stage_proxy_countries"] == {"checkout": "IN"}
    assert calls["promotion"] == ["paypal"]
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_generate_ba_link_exits_3_on_failure(capsys):
    from unittest.mock import patch

    ctx, _ = _ctx()
    with patch.object(pl, "generate_payment_link", return_value={"ok": False, "error": "gone"}):
        with pytest.raises(SystemExit) as exc:
            pl.generate_ba_link(_args(), ctx)
    assert exc.value.code == 3


# ── auto_pay / batch_auto_pay ───────────────────────────────────────────────


def test_auto_pay_needs_an_email_or_session_file(capsys):
    pl.auto_pay(SimpleNamespace(email="", session_file=""))
    assert "required with --auto-pay" in capsys.readouterr().out


def test_auto_pay_prints_the_success_summary(capsys):
    from unittest.mock import patch

    args = SimpleNamespace(
        email="a@b.c",
        session_file="",
        proxy=None,
        auto_pay_headless=True,
        auto_pay_timeout=30,
        auto_pay_reverse_only=False,
    )
    result = {"ok": True, "email": "a@b.c", "alias_email": "x@y.z", "paypal_status": "completed", "json_path": "s.json"}
    with patch("sms_tool.paypal.auto_pay", return_value=result) as run:
        pl.auto_pay(args)
    out = capsys.readouterr().out
    assert "Auto-pay completed successfully" in out
    assert "Card: [REDACTED]" in out
    assert run.call_args.kwargs["email"] == "a@b.c"
    assert run.call_args.kwargs["reverse_only"] is False


def test_auto_pay_reports_a_failure_and_failed_step(capsys):
    from unittest.mock import patch

    args = SimpleNamespace(
        email="",
        session_file="s.json",
        proxy=None,
        auto_pay_headless=False,
        auto_pay_timeout=30,
        auto_pay_reverse_only=True,
    )
    with patch(
        "sms_tool.paypal.auto_pay",
        return_value={"ok": False, "error": "declined", "failed_step": "confirm"},
    ):
        pl.auto_pay(args)
    out = capsys.readouterr().out
    assert "reverse-only" in out
    assert "Auto-pay failed: declined" in out
    assert "Failed step: confirm" in out


def test_batch_auto_pay_without_pending_accounts(capsys):
    from unittest.mock import patch

    args = SimpleNamespace(batch_auto_pay_limit=0, proxy=None, auto_pay_headless=True, auto_pay_timeout=5)
    with patch("sms_tool.storage.list_paypal_accounts", return_value=[]):
        pl.batch_auto_pay(args)
    assert "No pending accounts" in capsys.readouterr().out


def test_batch_auto_pay_summarises_ok_and_failed_rows(capsys):
    from unittest.mock import patch

    rows = [
        {"email": "ok@x.c", "paypal_status": "missing", "access_token": "at-1"},
        {"email": "bad@x.c", "paypal_status": "failed", "access_token": "at-2"},
    ]
    args = SimpleNamespace(batch_auto_pay_limit=5, proxy=None, auto_pay_headless=True, auto_pay_timeout=5)
    results = [{"ok": True, "email": "ok@x.c"}, {"ok": False, "email": "bad@x.c", "error": "declined"}]
    with (
        patch("sms_tool.storage.list_paypal_accounts", return_value=rows),
        patch("sms_tool.paypal.auto_pay", side_effect=results),
        patch.object(pl.time, "sleep"),
    ):
        pl.batch_auto_pay(args)
    out = capsys.readouterr().out
    assert "Batch auto-pay: 2 account(s)" in out
    assert "[OK] ok@x.c" in out
    assert "[FAIL] bad@x.c - declined" in out
    assert "Success: 1" in out and "Failed: 1" in out


# ── PayPal BA authorization queue commands ──────────────────────────────────


def test_list_paypal_ba_queue_emits_the_result():
    from unittest.mock import patch

    args = SimpleNamespace(paypal_ba_queue_limit=5, desktop_ipc=True)
    with (
        patch(
            "sms_tool.paypal.authorization_queue.list_paypal_ba_authorizations", return_value=[{"id": "1"}]
        ) as listed,
        patch("sms_tool.desktop.ipc.emit_result") as emitted,
    ):
        pl.list_paypal_ba_queue(args)
    listed.assert_called_once_with(limit=5)
    assert emitted.call_args.args[0] == {"ok": True, "total": 1, "results": [{"id": "1"}]}
    assert emitted.call_args.kwargs == {"enabled": True}


def test_process_paypal_ba_queue_wires_authorize_and_progress():
    from unittest.mock import patch

    args = SimpleNamespace(
        paypal_ba_queue_limit=2,
        proxy="http://p:1",
        auto_pay_headless=True,
        auto_pay_timeout=0,
        auto_pay_reverse_only=False,
        desktop_ipc=False,
    )
    seen: dict = {}

    def fake_process(authorize, *, limit, progress):
        seen["limit"] = limit
        seen["result"] = authorize({"email": "a@b.c", "approval_url": "https://paypal/cb"})
        progress({"stage": "start"})
        return {"ok": True, "results": []}

    with (
        patch("sms_tool.paypal.authorization_queue.process_paypal_ba_authorizations", side_effect=fake_process),
        patch("sms_tool.paypal.auto_pay", return_value={"ok": True}) as run,
        patch("sms_tool.desktop.ipc.emit_event") as emitted_event,
        patch("sms_tool.desktop.ipc.emit_result") as emitted_result,
    ):
        pl.process_paypal_ba_queue(args)

    assert seen["limit"] == 2
    assert run.call_args.kwargs["email"] == "a@b.c"
    assert run.call_args.kwargs["approval_url"] == "https://paypal/cb"
    assert run.call_args.kwargs["timeout"] == 180  # 0 clamps back to the 180 s default
    assert emitted_event.call_args.args[0] == {"stage": "start"}
    assert emitted_result.call_args.kwargs == {"enabled": False}
