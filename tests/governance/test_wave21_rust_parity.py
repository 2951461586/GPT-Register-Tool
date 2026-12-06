"""Wave-21 dual-mode (Rust vs pure-Python fallback) parity tests.

Covers all 11 Wave-21 migrated units across the 5 consolidated domain crates
plus the Rola residential session-ID egress key update:

- A1: sms-messaging-rs::icloud_html ({_parse_card_messages, _parse_generic_html_messages})
- A2: sms-accounts-rs::desktop_read_batch (_extract_desktop_row_bundle_batch)
- A3: sms-messaging-rs::mailbox_parsers ({_parse_mailbox_pool_text, _parse_mailbox_password_text})
- A4: sms-accounts-rs::account_inspection (_partition_accounts_batch)
- A5: sms-payment-rs::paypal_reverse_html (find_form_by_fields)
- A6: sms-registration-rs::data_saver ({should_abort_request, classify_request})
- B7: sms-accounts-rs::session_converter (convert_sessions_json)
- B8: sms-messaging-rs::cfworker_html (_normalize_cfworker_messages)
- B9: sms-payment-rs::checkout_contract_parse (extract_stripe_capability_evidence)
- B10: sms-messaging-rs::mail_otp (pick_latest_otp_candidate)
- B11: sms-kernel-rs::normalize_proxy_url ({normalize_proxy_url_batch, proxy_endpoints_batch})
- Plus: sms-accounts-rs::account_identity (proxy_egress_key for Rola sessions)
"""

from __future__ import annotations

import base64
import json

import pytest

from sms_tool.accounts import account_identity, account_inspection
from sms_tool.desktop import read as desktop_read
from sms_tool.mailbox import mail_otp, parsers as mailbox_parsers
from sms_tool.payment import checkout_contract
from sms_tool.paypal import reverse_protocol
from sms_tool.providers import cfworker_client, mailbox_icloud_url
from sms_tool.proxy import entry as proxy_entry, registry as proxy_registry, routing as proxy_routing
from sms_tool.registration_drivers import data_saver
from sms_tool.session import converter as session_converter


def _require_native(obj: object, label: str) -> None:
    if obj is None:
        pytest.skip(f"{label} native extension not built")


def _make_jwt(payload: dict) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').decode("ascii").rstrip("=")
    body = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    )
    return f"{hdr}.{body}.sig"


def test_a1_icloud_html_card_and_generic_parity(monkeypatch):
    _require_native(mailbox_icloud_url._NATIVE_PARSE_CARD_MESSAGES, "sms_messaging_rs.icloud_html")
    _require_native(mailbox_icloud_url._NATIVE_PARSE_GENERIC_HTML_MESSAGES, "sms_messaging_rs.icloud_html")

    card_html = """
    <html><body>
      <div class="card">
        <div class="fr">OpenAI <NoReply@OpenAI.com></div>
        <div class="su">Your ChatGPT code</div>
        <div class="dt">2026-04-01T10:00:00Z</div>
        <div class="bd">Use code <b>482917</b> to verify &amp; sign in.</div>
      </div>
      <article class="mail-card">
        <div class="meta">OpenAI</div>
        <div class="subject">Temporary verification code</div>
        <div class="date">Mon, 01 Apr 2026 11:00:00 +0000</div>
        <div class="body"><style>.x{color:#123456}</style><script>var z=999999;</script>Your ChatGPT code is 918273</div>
      </article>
      <div class="card">
        <div class="fr">Other</div>
        <div class="su">Naive time</div>
        <div class="dt">2026-04-01 09:30:00</div>
        <div class="bd">Welcome!</div>
      </div>
    </body></html>
    """
    rust_cards = mailbox_icloud_url._parse_card_messages(card_html, email="u@icloud.com", limit=25)
    monkeypatch.setattr(mailbox_icloud_url, "_NATIVE_PARSE_CARD_MESSAGES", None)
    py_cards = mailbox_icloud_url._parse_card_messages(card_html, email="u@icloud.com", limit=25)
    assert rust_cards == py_cards
    assert len(rust_cards) == 3

    generic_html = """
    <html><head><style>.a{color:#112233}</style></head><body>
      <div>noreply@openai.com</div>
      <p>Your ChatGPT verification code is <strong>654321</strong></p>
      <span>2026年04月01日 12:30:00</span>
    </body></html>
    """
    rust_gen = mailbox_icloud_url._parse_generic_html_messages(generic_html, email="u@icloud.com", limit=10)
    monkeypatch.setattr(mailbox_icloud_url, "_NATIVE_PARSE_GENERIC_HTML_MESSAGES", None)
    py_gen = mailbox_icloud_url._parse_generic_html_messages(generic_html, email="u@icloud.com", limit=10)
    assert rust_gen == py_gen
    assert len(rust_gen) == 1


def test_a2_desktop_read_bundle_batch_parity(monkeypatch):
    _require_native(desktop_read._NATIVE_DESKTOP_READ_BATCH, "sms_accounts_rs.desktop_read_batch")
    raw_jsons = [
        json.dumps(
            {
                "access_token": "eyJhbGciOiJSUzI1NiJ9.secret.sig",
                "account_scan": {"token_probe": {"status_code": 200}, "updated_at": 1700000000},
                "promotion": {
                    "status": "可领Plus｜可支付:card",
                    "state": "eligible",
                    "last_result": {"team_trial_eligible": True, "team_trial_state": "ready"},
                },
                "payment_qualification": {
                    "status": "超时",
                    "state": "error",
                    "last_conclusive": {"status": "可用"},
                },
                "cpa_import": {"ok": True},
                "sub2api_import": {"ok": "yes"},
                "paypal": {"amount_due": "2000", "currency": "usd"},
                "device_id": "dev-123",
                "identity_context": {"fingerprint_key": "fp-1"},
            }
        ),
        json.dumps({"paypal": {"expected_amount": "1234.5", "currency": "eur"}}),
        "{corrupt json",
    ]
    rust_out = desktop_read._extract_desktop_row_bundle_batch(raw_jsons, include_session=True)
    monkeypatch.setattr(desktop_read, "_NATIVE_DESKTOP_READ_BATCH", None)
    py_out = desktop_read._extract_desktop_row_bundle_batch(raw_jsons, include_session=True)
    assert rust_out == py_out


def test_a3_mailbox_parsers_pool_and_password_parity(monkeypatch):
    _require_native(mailbox_parsers._NATIVE_PARSE_MAILBOX_POOL_TEXT, "sms_messaging_rs.mailbox_parsers")
    _require_native(mailbox_parsers._NATIVE_PARSE_MAILBOX_PASSWORD_TEXT, "sms_messaging_rs.mailbox_parsers")
    long_ms = "M.C500_BAY.0.U.-" + "AbCdEf1234" * 10
    long_g = "1//0g" + "AbCdEfGhIj1234567890" * 3
    pool_text = (
        "# comment\n\n"
        "remail://carol@example.com---svc_tok---ord1---pid1\n"
        "smailr://dave@example.com---mbx_42\n"
        "alias@icloud.com----https://alias.example.test/read/tok1----extra----2fa\n"
        "cfworker://sample@example.test\n"
        f"gmail://frank@gmail.com----cid----csec----{long_g}\n"
        f"alice@outlook.com----pw1----{long_ms}----12345678-1234-1234-1234-123456789abc\n"
        "grace@hotmail.com---pw2---<YOUR_REFRESH_TOKEN>\n"
        "user@+aliasgmail.com---pw3---shorttok\n"
        "badline\n"
    )
    rust_events: list[str] = []
    monkeypatch.setattr(
        mailbox_parsers, "emit", lambda _logger, msg, *args, **kw: rust_events.append(msg % args if args else str(msg))
    )
    rust_rows = mailbox_parsers._parse_mailbox_pool_text(pool_text, "pool.txt")

    py_events: list[str] = []
    monkeypatch.setattr(mailbox_parsers, "_NATIVE_PARSE_MAILBOX_POOL_TEXT", None)
    monkeypatch.setattr(
        mailbox_parsers, "emit", lambda _logger, msg, *args, **kw: py_events.append(msg % args if args else str(msg))
    )
    py_rows = mailbox_parsers._parse_mailbox_pool_text(pool_text, "pool.txt")
    assert rust_rows == py_rows
    assert rust_events == py_events

    pw_text = "# hdr\nalice@gmail.com:app_pw\nbob@outlook.com:ms_pw\nno_colon\nbademail:pw\n"
    rust_pw_events: list[str] = []
    monkeypatch.setattr(
        mailbox_parsers,
        "emit",
        lambda _logger, msg, *args, **kw: rust_pw_events.append(msg % args if args else str(msg)),
    )
    rust_pw = mailbox_parsers._parse_mailbox_password_text(pw_text, "pw.txt")

    py_pw_events: list[str] = []
    monkeypatch.setattr(mailbox_parsers, "_NATIVE_PARSE_MAILBOX_PASSWORD_TEXT", None)
    monkeypatch.setattr(
        mailbox_parsers, "emit", lambda _logger, msg, *args, **kw: py_pw_events.append(msg % args if args else str(msg))
    )
    py_pw = mailbox_parsers._parse_mailbox_password_text(pw_text, "pw.txt")
    assert rust_pw == py_pw
    assert rust_pw_events == py_pw_events


def test_a4_account_inspection_partition_parity(monkeypatch):
    _require_native(account_inspection._NATIVE_PARTITION_ACCOUNTS_BATCH, "sms_accounts_rs.account_inspection")
    now_ts = 1_700_000_000.0
    accounts = [
        {"email": "valid@example.com", "access_token": "Bearer " + _make_jwt({"exp": 1_800_000_000})},
        {"email": "expiring@example.com", "access_token": _make_jwt({"exp": 1_700_000_100})},
        {"email": "expired@example.com", "access_token": _make_jwt({"exp": 1_699_999_000})},
        {"email": "marked@example.com", "access_token": _make_jwt({"exp": 1_800_000_000}), "quota_status": "401失效"},
        {"email": "deact@example.com", "raw_json": json.dumps({"error": "Your account has been deactivated."})},
        {"email": "revoked@example.com", "raw_json": json.dumps({"terminal_failure": {"code": "token_revoked"}})},
        {"email": "missing@example.com", "access_token": ""},
        {"email": "bad@example.com", "access_token": "not.a.jwt"},
    ]
    rust_res = account_inspection.partition_accounts_for_inspection(accounts, now=now_ts, skew_seconds=300)
    monkeypatch.setattr(account_inspection, "_NATIVE_PARTITION_ACCOUNTS_BATCH", None)
    py_res = account_inspection.partition_accounts_for_inspection(accounts, now=now_ts, skew_seconds=300)
    assert rust_res == py_res


def test_a5_paypal_find_form_by_fields_parity(monkeypatch):
    _require_native(reverse_protocol._NATIVE_FIND_FORM_BY_FIELDS, "sms_payment_rs.paypal_reverse_html")
    html = (
        '<form action="/step1"><input type="hidden" name="_csrf" value="t1">'
        '<input type="text" name="otpCode" value=""><select name="cc">'
        '<option value="GB">GB</option><option selected value="US">US</option></select></form>'
    )
    rust_res = reverse_protocol.find_form_by_fields(html, "https://www.paypal.com/signin", ["OTPCODE"])
    monkeypatch.setattr(reverse_protocol, "_NATIVE_FIND_FORM_BY_FIELDS", None)
    py_res = reverse_protocol.find_form_by_fields(html, "https://www.paypal.com/signin", ["OTPCODE"])
    assert rust_res == py_res
    assert rust_res is not None


def test_a6_data_saver_abort_and_classify_parity(monkeypatch):
    _require_native(data_saver._NATIVE_SHOULD_ABORT_REQUEST, "sms_registration_rs.data_saver")
    _require_native(data_saver._NATIVE_CLASSIFY_REQUEST, "sms_registration_rs.data_saver")
    cfg = data_saver.BrowserDataSaverConfig(enabled=True)
    cases = [
        ("https://chatgpt.com/ces/statsc/flush?x=1", "fetch", "POST"),
        ("https://challenges.cloudflare.com/cdn-cgi/challenge-platform/x.png", "image", "GET"),
        ("https://cdn.oaistatic.com/assets/app-abc.js", "script", "GET"),
        ("https://cdn.example.com/banner.png", "image", "GET"),
        ("data:image/png;base64,abc", "image", "GET"),
        ("https://chatgpt.com/backend-api/conversation", "fetch", "GET"),
    ]
    rust_abort = [data_saver.should_abort_request(u, rt, cfg) for u, rt, _ in cases]
    rust_cls = [data_saver.classify_request(u, rt, cfg, method=m, cache_enabled=True) for u, rt, m in cases]

    monkeypatch.setattr(data_saver, "_NATIVE_SHOULD_ABORT_REQUEST", None)
    monkeypatch.setattr(data_saver, "_NATIVE_CLASSIFY_REQUEST", None)
    py_abort = [data_saver.should_abort_request(u, rt, cfg) for u, rt, _ in cases]
    py_cls = [data_saver.classify_request(u, rt, cfg, method=m, cache_enabled=True) for u, rt, m in cases]
    assert rust_abort == py_abort
    assert rust_cls == py_cls


@pytest.mark.parametrize("fmt", ["sub2api", "cpa", "cockpit", "9router", "codex", "axonhub", "codexmanager"])
def test_b7_session_converter_json_batch_parity(monkeypatch, fmt):
    _require_native(session_converter._NATIVE_CONVERT_SESSIONS_JSON, "sms_accounts_rs.session_converter")
    fixed_time = 1_775_044_800.0
    monkeypatch.setattr(session_converter.time, "time", lambda: fixed_time)
    token = _make_jwt(
        {
            "sub": "user-123",
            "exp": 1_893_456_000,
            "https://api.openai.com/auth": {
                "chatgpt_account_id": "acc_999",
                "chatgpt_plan_type": "plus",
                "chatgpt_user_id": "user-123",
            },
            "https://api.openai.com/profile": {"email": "alice@example.com"},
        }
    )
    raw_doc = json.dumps(
        {
            "accounts": [
                {
                    "email": "alice@example.com",
                    "access_token": token,
                    "workspace_id": "ws_1",
                    "priority": 3,
                    "account_note": "primary",
                },
                {
                    "email": "bob@example.com",
                    "access_token": token,
                    "refresh_token": "rt_demo_12345",
                    "account_id": "acc_222",
                    "disabled": True,
                },
            ]
        }
    )
    rust_out = session_converter.convert_sessions_json(
        raw_doc, fmt=fmt, now_iso="2026-04-01T12:00:00Z", source_name="batch.json"
    )
    monkeypatch.setattr(session_converter, "_NATIVE_CONVERT_SESSIONS_JSON", None)
    py_out = session_converter.convert_sessions_json(
        raw_doc, fmt=fmt, now_iso="2026-04-01T12:00:00Z", source_name="batch.json"
    )
    assert rust_out == py_out


def test_b8_cfworker_normalize_messages_parity(monkeypatch):
    _require_native(cfworker_client._NATIVE_NORMALIZE_CFWORKER_MESSAGES, "sms_messaging_rs.cfworker_html")
    msgs = [
        {
            "id": "m1",
            "to_address": "other@liziai.cloud",
            "subject": "Skip me",
            "body": "code 111111",
        },
        {
            "id": "m2",
            "to_address": "Alice@liziai.cloud",
            "from": {"emailAddress": {"address": "noreply@openai.com"}},
            "subject": "=?utf-8?B?Q2hhdEdQVCBjb2Rl?=",
            "html": "<html><body><p>Your code is <b>482917</b></p></body></html>",
            "timestamp": 1_712_000_000_000,
        },
        {
            "id": "m3",
            "to": ["alice@liziai.cloud"],
            "sender": "OpenAI <noreply@openai.com>",
            "subject": "Plain subject",
            "body": {"content": "<div>Use 918273</div>"},
            "received_at": "2026-04-01T10:00:00Z",
        },
    ]
    rust_out = cfworker_client._normalize_cfworker_messages(
        msgs, email="alice@liziai.cloud", allow_missing_recipient=False, filter_mailbox=True, limit=10
    )
    monkeypatch.setattr(cfworker_client, "_NATIVE_NORMALIZE_CFWORKER_MESSAGES", None)
    py_out = cfworker_client._normalize_cfworker_messages(
        msgs, email="alice@liziai.cloud", allow_missing_recipient=False, filter_mailbox=True, limit=10
    )
    assert rust_out == py_out
    assert len(rust_out) == 2


def test_b9_checkout_contract_capability_evidence_parity(monkeypatch):
    _require_native(checkout_contract._NATIVE_EXTRACT_CAPABILITY_EVIDENCE, "sms_payment_rs.checkout_contract_parse")
    payloads = [
        {
            "currency": "eur",
            "payment_method_types": ["card", "kakao", "cpmt_hidden"],
            "payment_method_specs": [{"type": "card_payment"}, {"name": "grab-pay"}],
            "ordered_payment_method_types": ["paypal", "card"],
            "custom_payment_methods": [{"id": "cpmt_123"}, {"type": "go-pay"}],
            "total_summary": {"due": 0},
            "total": {"subtotal": 2000, "discount": 2000, "total": 0, "taxInclusive": 0},
        },
        {
            "checkout_session": {
                "currency_code": "jpy",
                "invoice": {"amount_due": "3,000"},
                "payment_method_types": ["card", "konbini"],
            }
        },
        {},
    ]
    for payload in payloads:
        rust_ev = checkout_contract.StripeCapabilityEvidence.from_payload(payload, fallback_currency="USD")
        with monkeypatch.context() as mp:
            mp.setattr(checkout_contract, "_NATIVE_EXTRACT_CAPABILITY_EVIDENCE", None)
            py_ev = checkout_contract.StripeCapabilityEvidence.from_payload(payload, fallback_currency="USD")
        assert rust_ev == py_ev


def test_b10_mail_otp_pick_latest_candidate_parity(monkeypatch):
    _require_native(getattr(mail_otp._NATIVE_MAIL_OTP, "pick_latest_otp_candidate", None), "sms_messaging_rs.mail_otp")
    msgs = [
        {
            "id": "m-seen",
            "subject": "Your ChatGPT verification code",
            "from": "noreply@openai.com",
            "receivedDateTime": "2026-04-01T10:05:00Z",
            "bodyPreview": "Your code is 999888",
            "toRecipients": [{"emailAddress": {"address": "user@gmail.com"}}],
        },
        {
            "id": "m-old",
            "subject": "Your ChatGPT login code",
            "from": "noreply@openai.com",
            "receivedDateTime": "2026-04-01T10:00:00Z",
            "bodyPreview": "Your code is 111222",
            "toRecipients": [{"emailAddress": {"address": "user@gmail.com"}}],
        },
        {
            "id": "m-tm1",
            "subject": "Your ChatGPT login code",
            "from": "noreply@tm1.openai.com",
            "receivedDateTime": "2026-04-01T10:04:00Z",
            "bodyPreview": "Your code is 333444",
            "toRecipients": [{"emailAddress": {"address": "user@gmail.com"}}],
        },
        {
            "id": "m-good",
            "subject": "Your ChatGPT verification code",
            "from": "bounces+abc@tm1.openai.com",
            "receivedDateTime": "2026-04-01T10:02:00Z",
            "body": {"content": "Enter verification code 556677"},
            "toRecipients": [{"emailAddress": {"address": "USER@gmail.com"}}],
        },
    ]
    rust_cand = mail_otp.pick_latest_otp_candidate(
        msgs,
        mailbox_email="user@gmail.com",
        requires_sender_filter=True,
        keyword="verification code|login code",
        issued_after_unix=1_775_037_600,
        seen_message_ids={"m-seen"},
        seen_message_received_ts=1_775_037_600,
    )
    monkeypatch.setattr(mail_otp, "_NATIVE_MAIL_OTP", None)
    py_cand = mail_otp.pick_latest_otp_candidate(
        msgs,
        mailbox_email="user@gmail.com",
        requires_sender_filter=True,
        keyword="verification code|login code",
        issued_after_unix=1_775_037_600,
        seen_message_ids={"m-seen"},
        seen_message_received_ts=1_775_037_600,
    )
    assert rust_cand == py_cand
    assert rust_cand == {"otp": "556677", "id": "m-good", "received_ts": 1_775_037_720}


def test_b11_proxy_batch_and_rola_egress_key_parity(monkeypatch):
    _require_native(proxy_entry._NATIVE_NORMALIZE_PROXY_URL_BATCH, "sms_kernel_rs.normalize_proxy_url")
    _require_native(proxy_entry._NATIVE_PROXY_ENDPOINTS_BATCH, "sms_kernel_rs.normalize_proxy_url")
    _require_native(account_identity._NATIVE_ACCOUNT_IDENTITY, "sms_accounts_rs.account_identity")
    pool = [
        "proxyus.example.test:2000:demo_1-country-us:pw1",
        "http://demo_1-country-us:pw1@proxyus.example.test:2000",
        "socks5h://demo_2-country-us:pw2@ProxyUS.Example.Test:2000",
        "bare-local-listener",
        "",
    ]
    rust_lane = proxy_routing.parse_lane_proxy_pool(pool)
    rust_eps = proxy_registry.endpoints_of(pool)
    rust_creds = proxy_registry._credentials(pool)
    rust_loaded = proxy_entry.load_proxy_pool({"proxy_pool": pool})

    monkeypatch.setattr(proxy_entry, "_NATIVE_NORMALIZE_PROXY_URL_BATCH", None)
    monkeypatch.setattr(proxy_entry, "_NATIVE_PROXY_ENDPOINTS_BATCH", None)
    py_lane = proxy_routing.parse_lane_proxy_pool(pool)
    py_eps = proxy_registry.endpoints_of(pool)
    py_creds = proxy_registry._credentials(pool)
    assert rust_lane == py_lane
    assert rust_eps == py_eps
    assert rust_creds == py_creds
    assert len(rust_loaded) == 2

    # Rola session-ID parity in account_identity::proxy_egress_key
    rola_1 = "socks5h://demo_1-country-us:pw@proxyus.example.test:2000"
    rola_2 = "socks5h://demo_2-country-us:pw@proxyus.example.test:2000"
    rust_k1 = account_identity.proxy_egress_key(rola_1)
    rust_k2 = account_identity.proxy_egress_key(rola_2)
    monkeypatch.setattr(account_identity, "_NATIVE_ACCOUNT_IDENTITY", None)
    py_k1 = account_identity.proxy_egress_key(rola_1)
    py_k2 = account_identity.proxy_egress_key(rola_2)
    assert rust_k1 == py_k1
    assert rust_k2 == py_k2
    assert rust_k1 != rust_k2
