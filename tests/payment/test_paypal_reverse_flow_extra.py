"""Offline tests for ``sms_tool.paypal.reverse`` block/captcha/form paths.

No network or browser runs: ``_safe_request`` is patched with scripted responses
and the solver / nodriver modules' entry points are replaced by fakes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from sms_tool.paypal import reverse as rev
from sms_tool.paypal import reverse_protocol as rp


def _client(**kw: Any) -> rev.PayPalReverseClient:
    kwargs: dict[str, Any] = dict(
        redirect_url="https://www.paypal.com/checkoutnow?token=EC-123",
        card={"number": "4111111111111111"},
        address={"line1": "1 Main St", "country": "US"},
        first_name="John",
        last_name="Doe",
        alias_email="j.doe@example.com",
        password="Passw0rd!",
        phone="+14155550123",
        sms_cfg={},
        timeout=15,
    )
    kwargs.update(kw)
    return rev.PayPalReverseClient(**kwargs)


def _resp(url: str = "https://www.paypal.com/signup", html: str = "ok", status: int = 200) -> Any:
    return SimpleNamespace(url=url, text=html, status_code=status, cookies={})


# ── _check_blocked ──────────────────────────────────────────────────────────


def test_check_blocked_skips_when_nodriver_solved() -> None:
    c = _client()
    c._captcha_solved_by_nodriver = True
    assert c._check_blocked('<div id="captcha-standalone"></div>', "step") is None


def test_check_blocked_solves_token_and_reloads_clean(monkeypatch) -> None:
    c = _client()
    c._current_url = "https://www.paypal.com/challenge"
    monkeypatch.setattr(c, "_try_solve_captcha", lambda html, step: "tok-1")
    submitted = []
    monkeypatch.setattr(c, "_submit_captcha_challenge", lambda html, tok: submitted.append(tok))
    monkeypatch.setattr(c, "_safe_request", lambda *a, **k: _resp(html="clean form"))
    monkeypatch.setattr(c, "_update_csrf", lambda r: None)
    assert c._check_blocked('<div id="captcha-standalone">x</div>', "email") is None
    assert submitted == ["tok-1"] and "clean form" in c._current_html


def test_check_blocked_fallback_paths(monkeypatch) -> None:
    c = _client()
    # CAPTCHA token returns but page is still CAPTCHA -> _NeedBrowserFallback
    monkeypatch.setattr(c, "_try_solve_captcha", lambda html, step: "tok-2")
    monkeypatch.setattr(c, "_submit_captcha_challenge", lambda html, tok: None)
    monkeypatch.setattr(c, "_safe_request", lambda *a, **k: _resp(html='<div id="captcha-standalone">still</div>'))
    monkeypatch.setattr(c, "_update_csrf", lambda r: None)
    with pytest.raises(rp._NeedBrowserFallback):
        c._check_blocked('<div id="captcha-standalone">start</div>', "email")

    # solver returns None -> fallback immediately
    monkeypatch.setattr(c, "_try_solve_captcha", lambda html, step: None)
    with pytest.raises(rp._NeedBrowserFallback):
        c._check_blocked('<div id="captcha-standalone">start</div>', "email")

    # nodriver cookie path where flag was set -> succeeds
    c2 = _client()

    def nd_solve(html: str, step: str) -> str:
        c2._captcha_solved_by_nodriver = True
        return "__nodriver_cookies__"

    monkeypatch.setattr(c2, "_try_solve_captcha", nd_solve)
    monkeypatch.setattr(c2, "_safe_request", lambda *a, **k: _resp(html="clean"))
    monkeypatch.setattr(c2, "_update_csrf", lambda r: None)
    assert c2._check_blocked("recaptcha", "email") is None

    # block pattern without CAPTCHA raises _NeedBrowserFallback
    with pytest.raises(rp._NeedBrowserFallback):
        _client()._check_blocked("Access denied for this request", "checkout")


def test_try_solve_captcha_three_step_ladder(monkeypatch) -> None:
    import sys

    # Step 1: hcaptcha bridge solver succeeds
    fake_solver = SimpleNamespace(
        CaptchaError=RuntimeError,
        _PAYPAL_RECAPTCHA_SITE_KEY="pk_fallback",
        extract_captcha_config=lambda html: {"type": "hcaptcha", "site_key": "sk-1", "rqdata": "r"},
        _solve_hcaptcha=lambda **kw: ("hc_tok", "ek"),
        _solve_recaptcha=lambda **kw: ("rc_tok", ""),
        solve_recaptcha_on_page=lambda **kw: ("page_tok", ""),
    )
    monkeypatch.setitem(sys.modules, "sms_tool.browser.captcha_solver", fake_solver)
    c = _client(proxy="socks5h://u:p@1.2.3.4:1080")
    assert c._try_solve_captcha("<html></html>", "s") == "hc_tok"
    assert c._captcha_token == "hc_tok" and c._captcha_ekey == "ek"

    # missing site_key and no captcha text -> None
    fake_solver.extract_captcha_config = lambda html: {"type": "", "site_key": ""}
    assert c._try_solve_captcha("<html>plain page</html>", "s") is None

    # Step 2: bridge fails with CaptchaError, browser page solver succeeds
    def bridge_fail(**kw: Any) -> Any:
        raise RuntimeError("bridge down")

    fake_solver.CaptchaError = RuntimeError
    fake_solver._solve_recaptcha = bridge_fail
    fake_solver.extract_captcha_config = lambda html: {"type": "recaptcha", "site_key": "sk-rc"}
    assert c._try_solve_captcha("captcha", "s") == "page_tok"

    # Step 3: both solvers fail -> nodriver returns cookies + final URL
    fake_solver.solve_recaptcha_on_page = lambda **kw: ("", "")

    class FakeJar:
        def __init__(self) -> None:
            self.set_calls = []

        def set(self, name, value, domain=None):
            self.set_calls.append((name, value, domain))

    fake_nodriver = SimpleNamespace(
        solve_captcha_with_nodriver=lambda **kw: {
            "ok": True,
            "cookies": {"cf_clearance": "abc"},
            "final_url": "https://www.paypal.com/signup",
        }
    )
    monkeypatch.setitem(sys.modules, "sms_tool.browser.nodriver_captcha", fake_nodriver)
    c._session = SimpleNamespace(cookies=FakeJar())
    result = c._try_solve_captcha("captcha", "s")
    assert result == "__nodriver_cookies__" and c._captcha_solved_by_nodriver is True
    assert c._current_url == "https://www.paypal.com/signup" and c._nodriver_cookies == {"cf_clearance": "abc"}


def test_submit_form_and_safe_request(monkeypatch) -> None:
    c = _client()
    c._current_url = "https://www.paypal.com/signup"
    c._csrf_token = "csrf-t"
    c._captcha_token = "cap-t"
    c._captcha_ekey = "ek-t"
    posted: list = []
    monkeypatch.setattr(c, "_safe_request", lambda method, url, **kw: posted.append((method, url, kw)) or _resp())

    c._submit_form("https://www.paypal.com/submit", {"a": "1", "b": None})
    method, url, kw = posted[-1]
    assert method == "POST" and "b" not in kw["data"]
    assert kw["data"]["g-recaptcha-response"] == "cap-t" and kw["data"]["recaptcha-ekey"] == "ek-t"
    assert c._captcha_token == "" and c._captcha_ekey == ""
    assert kw["headers"]["X-CSRF-Token"] == "csrf-t"

    # _safe_request wraps transport exceptions in _NeedBrowserFallback
    def bad_request(method, u, **kw):
        raise RuntimeError("timeout")

    c._session = SimpleNamespace(request=bad_request)
    monkeypatch.setattr(c, "_safe_request", rev.PayPalReverseClient._safe_request.__get__(c))
    with pytest.raises(rp._NeedBrowserFallback):
        c._safe_request("GET", "https://www.paypal.com/")


def test_steps_and_create_account_flow(monkeypatch) -> None:
    c = _client()

    # _step_email with form -> fills email and country, submits, updates html
    monkeypatch.setattr(
        c, "_find_signup_form", lambda: ("https://paypal/submit", {"email": "", "country": "", "x": "keep"})
    )
    monkeypatch.setattr(c, "_update_csrf", lambda r: None)
    monkeypatch.setattr(c, "_check_blocked", lambda html, step: None)
    monkeypatch.setattr(c, "_submit_form", lambda action, fields: _resp(html="after email"))
    c._step_email()
    assert c.alias_email and c._current_html == "after email"

    # js-only page without form raises fallback
    monkeypatch.setattr(c, "_find_signup_form", lambda: None)
    monkeypatch.setattr(c, "_is_js_only_page", lambda: True)
    with pytest.raises(rp._NeedBrowserFallback):
        c._step_email()

    # password / personal / phone steps
    for finder, method, fields, expected_field, expected_value in [
        ("_find_form_by_fields", c._step_password, {"password": "", "x": "1"}, "password", c.password),
        ("_find_form_by_fields", c._step_personal, {"firstName": "", "lastName": ""}, "firstName", "John"),
        ("_find_form_by_fields", c._step_phone, {"phoneNumber": ""}, "phoneNumber", c.phone),
    ]:
        captured = {}

        def submit(action, f):
            captured.update(f)
            return _resp()

        monkeypatch.setattr(c, finder, lambda *a: ("https://paypal/p", dict(fields)))
        monkeypatch.setattr(c, "_submit_form", submit)
        method()
        assert captured[expected_field] == expected_value

        # no form -> no-op
        monkeypatch.setattr(c, finder, lambda *a: None)
        method()

    # _create_account wraps a generic exception from a step in _NeedBrowserFallback
    def boom():
        raise RuntimeError("field invalid")

    monkeypatch.setattr(c, "_step_email", boom)
    with pytest.raises(rp._NeedBrowserFallback):
        c._create_account()

    # _load_initial_page reloads when nodriver CAPTCHA was solved
    urls = []

    def fetch(method, url, **kw):
        urls.append(url)
        return _resp(url="https://www.paypal.com/login?next=1", html="page")

    monkeypatch.setattr(c, "_safe_request", fetch)
    monkeypatch.setattr(c, "_update_csrf", lambda r: None)
    c._captcha_solved_by_nodriver = True
    c._current_url = "https://www.paypal.com/login?next=1"
    c._load_initial_page()
    assert len(urls) == 2 and c._current_html == "page"


def test_authorize_and_try_reverse_pay(monkeypatch) -> None:
    original_authorize = rev.PayPalReverseClient.authorize
    # try_reverse_pay wraps PayPalReverseClient.authorize into a dict
    fake_result = rev.ReversePayResult(ok=True, email="a@b.c", access_token="at")
    monkeypatch.setattr(rev.PayPalReverseClient, "authorize", lambda self: fake_result)
    out = rev.try_reverse_pay(
        redirect_url="https://www.paypal.com/checkoutnow?token=1",
        card={},
        address={},
        first_name="A",
        last_name="B",
        alias_email="a@b.c",
        password="p",
        phone="",
        sms_cfg={},
    )
    assert out["ok"] is True and out["email"] == "a@b.c"

    # authorize() outer catch: generic exception becomes failed result with failed_step="unknown", session closed
    monkeypatch.setattr(rev.PayPalReverseClient, "authorize", original_authorize)
    closed = []
    c = _client()
    monkeypatch.setattr(
        rev.PayPalReverseClient, "_do_authorize", lambda self: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    monkeypatch.setattr(
        rev.PayPalReverseClient, "_new_session", lambda self: SimpleNamespace(close=lambda: closed.append(True))
    )
    res = c.authorize()
    assert res.ok is False and res.failed_step == "unknown" and closed == [True]
