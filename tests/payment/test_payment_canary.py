"""T0 canary: the verdict rules, not the network."""

from __future__ import annotations

from types import SimpleNamespace

from sms_tool.payment.canary import format_report, run_t0
from sms_tool.transport import endpoints

_BUNDLE = 'var r=/*! STRIPE_JS_BUILD_SALT 409dbefc85*/"409dbefc85"'


def _resp(status: int, text: str = "") -> SimpleNamespace:
    return SimpleNamespace(status_code=status, text=text)


def _fake_http(statuses: dict[str, int], bundle: str = _BUNDLE):
    def get(url: str):
        return _resp(statuses.get(url, 0), bundle if url.endswith("/v3/") else "")

    def post(url: str):
        return _resp(statuses.get(url, 0))

    return get, post


def _healthy_statuses() -> dict[str, int]:
    return {
        endpoints.CHATGPT_CHECKOUT_TAXES: 401,
        endpoints.CHATGPT_CHECKOUT_CONFIRM: 401,
        endpoints.STRIPE_PAYMENT_METHODS: 401,
    }


def _run(statuses: dict[str, int], *, sentinel_ok: bool = True, egress_ok: bool = True):
    get, post = _fake_http(statuses)
    return run_t0(
        proxy="http://u:p@1.2.3.4:8080",
        pinned_build="409dbefc85",
        http_get=get,
        http_post=post,
        sentinel_mint=lambda **_: (
            {"openai-sentinel-token": "x", "openai-sentinel-so-token": "y"} if sentinel_ok else {}
        ),
        egress_probe=lambda *a, **k: SimpleNamespace(ok=egress_ok, country_code="US", error=""),
    )


def test_healthy_pool_passes_all_five_checks():
    report = _run(_healthy_statuses())
    assert report["ok"] is True
    assert report["failed"] == [] and report["unknown"] == []
    assert set(report["checks"]) == {"egress", "sentinel", "auth_shape", "stripe_api", "stripe_js"}
    assert "payment canary T0: OK" in format_report(report)


def test_anonymous_200_is_a_failure_not_a_pass():
    statuses = _healthy_statuses()
    statuses[endpoints.CHATGPT_CHECKOUT_CONFIRM] = 200
    report = _run(statuses)
    assert report["ok"] is False
    assert "auth_shape" in report["failed"]
    assert report["checks"]["auth_shape"]["endpoints"]["confirm"]["verdict"] == "fail"


def test_transport_failure_is_unknown_and_still_fails_the_run():
    statuses = _healthy_statuses()
    statuses[endpoints.STRIPE_PAYMENT_METHODS] = 0
    report = _run(statuses)
    assert report["ok"] is False  # an unproven chain is not a working chain
    assert "stripe_api" in report["unknown"]
    assert "stripe_api" in report["failed"]
    assert report["checks"]["stripe_api"]["ok"] is False


def test_stripe_js_drift_is_reported_and_fails_the_run():
    get, post = _fake_http(_healthy_statuses(), bundle="/*! STRIPE_JS_BUILD_SALT aaaaaaaaaa*/")
    report = run_t0(
        proxy="",
        pinned_build="409dbefc85",
        http_get=get,
        http_post=post,
        sentinel_mint=lambda **_: {"openai-sentinel-token": "x"},
        egress_probe=lambda *a, **k: SimpleNamespace(ok=True, country_code="US", error=""),
    )
    assert report["checks"]["stripe_js"]["status"] == "drift"
    assert "stripe_js" in report["failed"]


def test_missing_sentinel_and_dead_egress_fail_their_checks():
    report = _run(_healthy_statuses(), sentinel_ok=False, egress_ok=False)
    assert report["checks"]["sentinel"]["status"] == "fail"
    assert report["checks"]["egress"]["status"] == "fail"
    assert set(report["failed"]) == {"egress", "sentinel"}
