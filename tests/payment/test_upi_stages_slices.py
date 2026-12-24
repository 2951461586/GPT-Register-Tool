"""Offline slice tests for ``sms_tool.upi_link.stages``.

Each test drives real ``_stage_*`` functions with ``UpiStageContext`` fixtures
from ``tests/upi_replay.py`` and a scripted ``ops`` bag -- no network, no Stripe
calls, no checkout side effects.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import upi_replay as UR  # noqa: E402

from sms_tool.upi_link import stages as S  # noqa: E402

M: Any = S


class _Ops:
    """Ops bag: explicit overrides win, everything else returns a safe default."""

    def __init__(self, **overrides: Any) -> None:
        self._ov = overrides
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(name)
            return {}

        return call

    def __getitem__(self, key: str) -> Any:
        return self._ov.get(key, getattr(self, key))

    def override(self, **kwargs: Any) -> None:
        self._ov.update(kwargs)

    # route overrides through __getattribute__ so explicit keys are used
    def __getattribute__(self, name: str) -> Any:
        if name not in ("_ov", "override", "calls", "__getattr__", "__getattribute__", "__getitem__"):
            ov = object.__getattribute__(self, "_ov") if "_ov" in object.__getattribute__(self, "__dict__") else {}
            if name in ov:
                return ov[name]
        return object.__getattribute__(self, name)


def _state(**overrides: Any) -> Any:
    return UR.build_state(**overrides)[0]


def test_stage_pre_exit_india_probe_and_egress_gate() -> None:
    # probe disabled + egress ok -> None
    state = _state()
    ops = _Ops(_upi_india_exit_probe_enabled=lambda cfg: False, _upi_assert_egress_contract=lambda rc: None)
    assert M._stage_pre_exit(ops, state) is None

    # probe enabled rotates all three proxies then gates; failure dict returned
    rc = state._rc
    ops2 = _Ops(
        _upi_india_exit_probe_enabled=lambda cfg: True,
        _upi_india_exit_attempts=lambda cfg: 3,
        _upi_india_exit_timeout=lambda cfg: 5.0,
        _upi_select_india_exit=lambda proxy, **kw: "http://in-new:1000",
        _upi_assert_egress_contract=lambda rc: {"ok": False, "error_code": "egress_country_mismatch"},
    )
    out = M._stage_pre_exit(ops2, state)
    assert out and out["error_code"] == "egress_country_mismatch"
    assert state.checkout_proxy == "http://in-new:1000" and state.provider_proxy == "http://in-new:1000"
    assert state.approve_proxy == "http://in-new:1000"
    assert rc.checkout_proxy == "http://in-new:1000"


def test_precheckout_zero_cache_and_zero_ineligible_gates() -> None:
    # zero cache reader returns ("bad", 1999); scheduling enabled -> early refusal
    proxy_state = SimpleNamespace(zero_status=lambda proxy, country: ("bad", 1999))
    state = _state(
        proxy_state=proxy_state, upi_cfg={"zero_cache_scheduling": True, "zero_cache_skip_bad": True}, require_zero=True
    )
    out = M._upi_precheckout_gate(state)
    assert out and out["error_code"] == "zero_cache_bad_exit" and out["amount"] == 1999

    # reader raising is swallowed and scheduling off -> None
    def boom_reader(p, c):
        raise RuntimeError("no state")

    state2 = _state(proxy_state=SimpleNamespace(zero_status=boom_reader), require_zero=False)
    assert M._upi_precheckout_gate(state2) is None

    # P2 account zero ineligibility cooldown -> refusal
    state3 = _state(account_key="acct-key-1", upi_cfg={"zero_eligibility_precheck": True}, require_zero=True)
    from sms_tool.upi_link import gate_stages

    orig = gate_stages._zero_ineligible_cooldown
    try:
        setattr(gate_stages, "_zero_ineligible_cooldown", lambda key: (True, 42.0))
        out3 = M._upi_precheckout_gate(state3)
        assert out3 and out3["error_code"] == "zero_ineligible_cached"
    finally:
        setattr(gate_stages, "_zero_ineligible_cooldown", orig)


def test_stage_free_trial_gates() -> None:
    state = _state(
        ft_status={
            "due": 1999,
            "has_free_trial": False,
            "has_upi": True,
            "coupon_name": "none",
            "percent_off": 0,
            "payment_method_types": ["upi"],
        },
        pm_types=["upi"],
    )
    ops = _Ops(_upi_record_zero_result=lambda *a, **k: None, _upi_get_free_trial_status=lambda init: state.ft_status)
    out = M._stage_free_trial(ops, state)
    assert out and out["error_code"] == "no_free_trial"

    state2 = _state(
        pm_types=["card"],
        ft_status={
            "due": 0,
            "has_free_trial": True,
            "has_upi": False,
            "coupon_name": "x",
            "percent_off": 100,
            "payment_method_types": ["card"],
        },
    )
    out2 = M._stage_free_trial(
        _Ops(_upi_record_zero_result=lambda *a, **k: None, _upi_get_free_trial_status=lambda init: state2.ft_status),
        state2,
    )
    assert out2 and out2["error_code"] == "upi_not_available"


def test_stage_tax_customer_and_repeat_tax() -> None:
    class FakeStripe:
        def __init__(self, responses):
            self._responses = list(responses)
            self.bodies = []

        def post(self, url, data=None, timeout=None):
            self.bodies.append(data)
            item = self._responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    # tax region 200 -> refreshed init applied; line2 included
    r200 = SimpleNamespace(status_code=200, text="ok", json=lambda: {"total_summary": {"due": 0}})
    state = _state(
        update_tax_region=True,
        stripe=FakeStripe([r200]),
        ctx={},
        stripe_js_id="sj",
        billing={
            "country": "IN",
            "postal_code": "400001",
            "state": "MH",
            "city": "Mumbai",
            "line1": "1 Rd",
            "line2": "Apt 2",
        },
    )
    ops = _Ops(
        _upi_elements_session_params=lambda ctx: {"elements_session_id": "el-1"},
        _upi_dump_http=lambda *a, **k: None,
        _upi_rebuild_ctx=lambda ctx, init, fp, sj: {"rebuilt": True, "checkout_amount": 0},
        _upi_repeat_tax_region=lambda cfg: True,
        _upi_stripe_init=lambda *a: {"second_init": True},
    )
    assert M._stage_tax_customer(ops, state) is None
    assert state.tax_body["tax_region[line2]"] == "Apt 2" and state.init == {"total_summary": {"due": 0}}

    # repeat tax 200 + customer data 400 (non-fatal)
    r400 = SimpleNamespace(status_code=400, text="bad", json=lambda: {})
    r200b = SimpleNamespace(status_code=200, text="ok", json=lambda: {"due": 0})
    state.stripe = FakeStripe([r200b, r400])
    state.update_customer_data = True
    assert M._stage_repeat_tax(ops, state) is None
    assert len(state.stripe.bodies) == 2

    # tax transport error (non-fatal) and repeat_tax disabled / customer transport error
    state_err = _state(
        update_tax_region=True,
        update_customer_data=True,
        stripe=FakeStripe([RuntimeError("net"), RuntimeError("net2")]),
        ctx={},
        stripe_js_id="sj",
    )
    ops_err = _Ops(
        _upi_repeat_tax_region=lambda cfg: False,
        _upi_elements_session_params=lambda ctx: {},
        _upi_dump_http=lambda *a, **k: None,
    )
    assert M._stage_tax_customer(ops_err, state_err) is None
    assert M._stage_repeat_tax(ops_err, state_err) is None

    # repeat_tax enabled, re-init raises (non-fatal)
    def bad_init(*a):
        raise RuntimeError("init down")

    state_reinit = _state(update_tax_region=True, stripe=FakeStripe([]), ctx={}, stripe_js_id="sj", tax_body={})
    assert (
        M._stage_repeat_tax(
            _Ops(
                _upi_repeat_tax_region=lambda cfg: True, _upi_stripe_init=bad_init, _upi_dump_http=lambda *a, **k: None
            ),
            state_reinit,
        )
        is None
    )


def test_stage_cpmt_and_oaics_branches() -> None:
    state = _state(checkout_data={"custom_payment_methods": [{"id": "cpmt_upi", "type": "upi"}]})
    ops = _Ops(
        _upi_custom_payment_method_id=lambda cpm: "cpmt_upi_1",
        _upi_run_cpmt_flow=lambda *a, **k: {"ok": True, "via": "cpmt"},
    )
    assert M._stage_cpmt(ops, state)["via"] == "cpmt"

    state2 = _state(checkout_data={})
    assert M._stage_cpmt(_Ops(_upi_custom_payment_method_id=lambda cpm: ""), state2) is None

    state3 = _state(is_oaics=True, _oaics_state={"amount": 0}, stripe="stripe", cs="cs", ctx={})
    ops3 = _Ops(_upi_run_oaics_flow=lambda *a, **k: {"ok": True, "via": "oaics"})
    assert M._stage_oaics(ops3, state3)["via"] == "oaics"
    assert M._stage_oaics(_Ops(), _state(is_oaics=False)) is None


def test_stage_mandate_and_resubmit_fresh_pm() -> None:
    # Stage 6b without setup intent emits fallback message
    state = _state(confirm_data={}, approval_data={})
    ops = _Ops()
    assert M._stage_mandate(ops, state) is None

    # fresh PM resubmission success and failure paths
    r_ok = SimpleNamespace(status_code=200, json=lambda: {"id": "cs_1"})
    stripe = SimpleNamespace(post=lambda *a, **k: r_ok)
    state2 = _state(
        stripe=stripe,
        ctx={},
        billing={},
        fingerprint={},
        device_id="d",
        stripe_js_id="sj",
        return_url="https://chatgpt.com",
        payment_method_selection_flow="",
        init={},
    )
    ops2 = _Ops(
        _upi_create_upi_pm=lambda *a: "pm_fresh",
        _upi_build_confirm_body=lambda *a, **k: {"pm": "pm_fresh"},
        _upi_dump_http=lambda *a, **k: None,
    )
    assert M._redirect_resubmit_with_fresh_pm(ops2, state2, {}) == "pm_fresh"
    assert state2.pm_id == "pm_fresh"

    def bad_pm(*a: Any) -> Any:
        raise RuntimeError("pm refused")

    ops3 = _Ops(_upi_create_upi_pm=bad_pm)
    assert M._redirect_resubmit_with_fresh_pm(ops3, state2, {}) == ""

    r_fail = SimpleNamespace(status_code=400, text="bad", json=lambda: {"error": "declined"})
    state3 = _state(
        stripe=SimpleNamespace(post=lambda *a, **k: r_fail),
        ctx={},
        billing={},
        fingerprint={},
        device_id="d",
        stripe_js_id="sj",
        return_url="https://chatgpt.com",
        payment_method_selection_flow="",
        init={},
    )
    ops4 = _Ops(
        _upi_create_upi_pm=lambda *a: "pm_fresh",
        _upi_build_confirm_body=lambda *a, **k: {},
        _upi_dump_http=lambda *a, **k: None,
    )
    assert M._redirect_resubmit_with_fresh_pm(ops4, state3, {}) == ""


def test_stage_redirect_paths() -> None:
    # confirm response already carries redirect -> no poll needed, resolves to instructions, link_type instructions
    state = _state(
        confirm_data={"next_action": "x"},
        approval_data={},
        init={"stripe_hosted_url": "https://checkout.stripe.com/c/pay/cs_replay_1"},
        stripe="stripe",
        pm_id="pm_1",
        ctx={},
        poll_max_attempts=2,
        wait_paid=False,
        qr_path="",
    )
    ops = _Ops(
        _upi_extract_redirect_url=lambda src: "https://pay.stripe.com/upi/instructions/123",
        _upi_extract_qr_candidates=lambda src: [],
        _upi_qr_image_kind=lambda u: "png",
        _upi_extract_next_action=lambda src: {},
        _upi_resolve_external_redirect=lambda stripe, url: url,
        _upi_is_instructions_url=lambda u: "instructions" in str(u),
        _upi_hydrate_qr_data=lambda qr_data, proxy, fp: qr_data,
        _normalize_hosted_checkout_url=lambda u: u,
        _write_qr_png=lambda data, path: "runtime/test.png",
    )
    assert M._stage_redirect(ops, state) is None
    assert state.upi_uri == "" and state.link_type == "upi_instructions_url"

    # poller raises retryable -> second confirm -> no redirect -> hosted fallback, wait_paid true
    def poller_down(*a, **k):
        raise RuntimeError("redirect url resolution timeout")

    state2 = _state(
        confirm_data={},
        approval_data={},
        init={},
        stripe="s",
        pm_id="",
        ctx={},
        poll_max_attempts=1,
        wait_paid=True,
        paid_timeout=5.0,
        qr_path="",
    )
    ops2 = _Ops(
        _upi_extract_redirect_url=lambda src: "",
        _upi_extract_qr_candidates=lambda src: [],
        _upi_qr_image_kind=lambda u: "",
        _upi_extract_next_action=lambda src: {},
        _upi_poll_payment_page=poller_down,
        _upi_should_retry_second_confirm=lambda exc: True,
        _upi_stripe_init=lambda *a: None,
        _normalize_hosted_checkout_url=lambda u: "https://pay.openai.com/c/pay/cs_replay_1",
        _upi_is_instructions_url=lambda u: False,
        _upi_hydrate_qr_data=lambda qr_data, proxy, fp: {"mobile_auth_url": "upi://pay?pa=test"},
        _write_qr_png=lambda data, path: "",
        _upi_wait_paid=lambda *a, **k: {"paid": True, "payment_status": "paid"},
    )
    assert M._stage_redirect(ops2, state2) is None
    assert state2.upi_uri == "upi://pay?pa=test" and state2.paid_state["paid"] is True

    # poller raises non-retryable -> exception propagates
    def poller_fatal(*a, **k):
        raise RuntimeError("fatal poll")

    state3 = _state(confirm_data={}, approval_data={}, stripe="s", pm_id="", ctx={}, poll_max_attempts=1)
    ops3 = _Ops(
        _upi_extract_redirect_url=lambda src: "",
        _upi_extract_qr_candidates=lambda src: [],
        _upi_extract_next_action=lambda src: {},
        _upi_poll_payment_page=poller_fatal,
        _upi_should_retry_second_confirm=lambda exc: False,
    )
    with pytest.raises(RuntimeError, match="fatal poll"):
        M._stage_redirect(ops3, state3)


def test_stage_verify_verified_inconclusive_and_rejected() -> None:
    # verified
    state = _state(
        qr_data={"hosted_instructions_url": "https://pay.stripe.com/upi/instructions/1"},
        redirect_url="https://pay.stripe.com/upi/instructions/1",
        upi_uri="upi://pay?pa=x",
        qr_data_str="upi://pay?pa=x",
        hosted_url="https://pay.openai.com",
        written_qr_path="p.png",
        expires_at=123,
        link_type="upi_deep_link",
        paid_state={"paid": False, "payment_status": "not_requested"},
        pm_types=["upi"],
        approval_ok=True,
        approval_blocked=False,
    )
    ops = _Ops(
        _upi_verify_instructions_verdict=lambda url, proxy=None: (True, "ok", ""),
        _upi_is_instructions_url=lambda u: "instructions" in str(u),
        _upi_link_unverified_contract=lambda code, label: {"error_code": code},
    )
    out = M._stage_verify(ops, state)
    assert out["ok"] is True and out["link_verified"] is True and out["url"] == "upi://pay?pa=x"

    # rejected -> unverified contract merged into result with ok False
    ops2 = _Ops(
        _upi_verify_instructions_verdict=lambda url, proxy=None: (False, "wrong amount", "amount_mismatch"),
        _upi_is_instructions_url=lambda u: "instructions" in str(u),
        _upi_link_unverified_contract=lambda code, label: {"error_code": code, "link_unverified": True},
    )
    out2 = M._stage_verify(ops2, state)
    assert out2["ok"] is False and out2["error_code"] == "amount_mismatch"

    # no instructions URL -> verification label no_instructions_url
    state3 = _state(qr_data={}, redirect_url="", hosted_url="https://pay.openai.com", paid_state={})
    ops3 = _Ops(_upi_is_instructions_url=lambda u: False)
    out3 = M._stage_verify(ops3, state3)
    assert out3["verification"] == "no_instructions_url"
