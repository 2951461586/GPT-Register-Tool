"""Dual-mode Python vs Rust parity tests for Wave-19 `rust-anything` units.

Covers the 4 Wave-19 additions across `sms-kernel-rs` and `sms-messaging-rs`:
- `normalize-proxy-url-rs`: `parse_proxy`, `parse_proxy_list`, `rotate_session`
- `sanitize-text-rs`: `sanitize_command_args`
- `proxy-health-rank-rs`: `proxy_health_key`, `proxy_health_template_key`, `rank_proxies`
- `imap-rfc822-parse-rs` & `cfworker-html-rs`: `_decode_header_text`, `_select_imap_folders`,
  `_parse_imap_rfc822` / `imap_message_to_graph_shape`, `_decode_rfc822_body`
"""

from __future__ import annotations

from email.message import EmailMessage
import json

import pytest

from sms_tool.kernel import sanitizer
from sms_tool.providers import cfworker_client, outlook_imap_client
from sms_tool.proxy import entry as proxy_entry
from sms_tool.proxy import health as proxy_health


def test_wave19_proxy_entry_parse_and_list_match_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    if proxy_entry._NATIVE_PARSE_PROXY is None or proxy_entry._NATIVE_PARSE_PROXY_LIST is None:
        pytest.skip("sms-kernel-rs Wave-19 normalize_proxy_url symbols not built in this environment")

    samples = [
        "",
        None,
        "   ",
        "gate.kookeey.info:1000:user:pass-JP",
        "gate.example:8080：user：pass",
        "http://user%40a:p%3Ass@host.example:8080",
        "socks5h://user-region-us-sid-abc123:pw@us.lajiaohttp.net:2000",
        "socks://u:p@h",
        "1.2.3.4:9999",
        "http://host",
        "http://host:0",
        "socks5://host:0",
        "[::1]:8080:u:p",
        "http://[::1]:8080",
        "socks5://u:p@[::1]:1080",
        "weird://host:1234",
        "user:pass@host:3128",
    ]
    rust_single = [(proxy_entry.parse_proxy(raw, s)) for raw in samples for s in ("http", "socks5")]
    pool = [
        "gate.kookeey.info:1000:user:pass-JP",
        "gate.kookeey.info:1000:user:pass-JP",
        "socks5://u:p@a:1080",
        "socks://u:p@a:1080",
        "[::1]:8080:u:p",
        "bad",
        "",
    ]
    rust_list = proxy_entry.parse_proxy_list(pool, "http")

    monkeypatch.setattr(proxy_entry, "_NATIVE_PARSE_PROXY", None)
    monkeypatch.setattr(proxy_entry, "_NATIVE_PARSE_PROXY_LIST", None)
    py_single = [(proxy_entry.parse_proxy(raw, s)) for raw in samples for s in ("http", "socks5")]
    py_list = proxy_entry.parse_proxy_list(pool, "http")

    assert rust_single == py_single
    assert rust_list == py_list


def test_wave19_proxy_rotate_session_preserves_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    if proxy_entry._NATIVE_ROTATE_SESSION is None:
        pytest.skip("sms-kernel-rs Wave-19 rotate_session not built in this environment")

    templates = [
        ("http://user-region-US-sid-abc12345-t-5:pw@gw.example:8080", "jp"),
        ("http://user-geo-VN-sid-998877-ttl-10:pw@9http.example:2000", "us"),
        ("http://SYNTHACCT7tbr_1-country-vn:pw@gate.rola.vip:2000", ""),
        ("http://acct_custom_zone_DE_s1:pw@ipwo.example:9000", "jp"),
        ("http://u:base-US-abc123-5m@kookeey.example:1000", "tr"),
        ("http://u:pass_country-de_session-11223344_lifetime-30m@iproyal.example:12321", "us"),
    ]
    for url, iso in templates:
        rotated = proxy_entry.rotate_session(url, iso)
        assert rotated != url
        # Session-stripped template (with retargeted region) matches pure-Python retarget_region.
        expected_base = proxy_entry.retarget_region(url, iso) if iso else url
        assert proxy_entry.strip_session_id(rotated) == proxy_entry.strip_session_id(expected_base)

    # 1-digit Rola & short SIDs must expand to >= 8 chars identically in Rust and Python.
    rola_short = "http://SYNTHACCT7tbr_1-country-vn:pw@gate.rola.vip:2000"
    rust_rola = proxy_entry.rotate_session(rola_short, "")
    parsed_rola = proxy_entry.parse_proxy(rust_rola)
    assert parsed_rola is not None
    rust_sid = parsed_rola.username.split("_", 1)[1].split("-country-", 1)[0]
    assert len(rust_sid) == 8 and rust_sid.isdigit()

    # Noop templates must match Python identically.
    noops = ["", "http://plainuser:plainpass@host:8080", "http://SYNTHACCT7tbr_1:pw@host:2000"]
    rust_noops = [proxy_entry.rotate_session(u, "US") for u in noops]
    monkeypatch.setattr(proxy_entry, "_NATIVE_ROTATE_SESSION", None)
    py_noops = [proxy_entry.rotate_session(u, "US") for u in noops]
    assert rust_noops == py_noops


def test_wave19_sanitize_command_args_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    if sanitizer._NATIVE_SANITIZER is None or not hasattr(sanitizer._NATIVE_SANITIZER, "sanitize_command_args"):
        pytest.skip("sms-kernel-rs Wave-19 sanitize_command_args not built in this environment")

    samples = [
        [],
        ["python", "-m", "sms_tool", "--proxy", "http://user:pass@gate.example:8080"],
        ["--email-password=mysecret", "--token", "tok_12345", "--workers", "4"],
        ["--api-key=secret_key", "Bearer eyJhbGciOiJIUzI1NiJ9.aaa.bbb", "--password", "pw123"],
        ["--password"],
    ]
    rust_out = [sanitizer.sanitize_command_args(s) for s in samples]
    monkeypatch.setattr(sanitizer, "_NATIVE_SANITIZER", None)
    py_out = [sanitizer.sanitize_command_args(s) for s in samples]
    assert rust_out == py_out


def test_wave19_proxy_health_rank_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    if proxy_health._NATIVE_PROXY_HEALTH is None:
        pytest.skip("sms-kernel-rs Wave-19 proxy_health_rank not built in this environment")

    now = 1_700_000_000.0
    proxies = [
        "http://user-region-us-sess-000001-sessTime-10:pw@gate-1.example:8668",
        "http://user-region-us-sess-000002-sessTime-10:pw@gate-2.example:8668",
        "http://user-region-us-sess-000003-sessTime-10:pw@gate-3.example:8668",
        "http://user-region-us-sess-000004-sessTime-10:pw@gate-4.example:8668",
        "socks5://127.0.0.1:7897",
        "http://plain.example:8080",
        "http://user-region-us-sess-000001-sessTime-10:pw@gate-1.example:8668",
    ]
    health_json = json.dumps(
        {
            proxy_health.proxy_health_template_key(proxies[0]): {
                "success": 8,
                "failure": 1,
                "cooldown_until": 0,
                "updated_at": now - 60,
            },
            proxy_health.proxy_health_template_key(proxies[1]): {
                "success": 0,
                "failure": 4,
                "cooldown_until": now + 120,
                "updated_at": now - 10,
            },
            proxy_health.proxy_health_template_key(proxies[2]): {
                "success": 0,
                "failure": 2,
                "cooldown_until": 0,
                "updated_at": now - 90_000,
            },
            proxy_health.proxy_health_key(proxies[3]): {},  # empty row stays falsy like Python's `or`
            "plain.example:8080": {"success": 1, "failure": 0, "cooldown_until": 0, "updated_at": now - 30},
        }
    )

    rust_keys = [proxy_health.proxy_health_key(p) for p in proxies]
    rust_tkeys = [proxy_health.proxy_health_template_key(p) for p in proxies]
    rust_ranked = proxy_health.rank_proxies(health_json, proxies, now)

    monkeypatch.setattr(proxy_health, "_NATIVE_PROXY_HEALTH_KEY", None)
    monkeypatch.setattr(proxy_health, "_NATIVE_PROXY_HEALTH_TEMPLATE_KEY", None)
    monkeypatch.setattr(proxy_health, "_NATIVE_RANK_PROXIES", None)

    py_keys = [proxy_health.proxy_health_key(p) for p in proxies]
    py_tkeys = [proxy_health.proxy_health_template_key(p) for p in proxies]
    py_ranked = proxy_health.rank_proxies(health_json, proxies, now)

    assert rust_keys == py_keys
    assert rust_tkeys == py_tkeys
    assert rust_ranked == py_ranked


def test_wave19_imap_and_cfworker_rfc822_match_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    if outlook_imap_client._NATIVE_IMAP_PARSE is None or cfworker_client._NATIVE_DECODE_RFC822_BODY is None:
        pytest.skip("sms-messaging-rs Wave-19 imap_rfc822_parse not built in this environment")

    headers = [
        "",
        "Plain Subject",
        "=?utf-8?B?WW91ciBDaGF0R1BUIGNvZGUgaXMgMTIzNDU2?=",
        "=?utf-8?Q?Your_ChatGPT_code:_=34=38=32=39=31=30?=",
        "=?utf-8?B?5L2g5aW9?= =?utf-8?B?5LiW55WM?=",
        "Prefix =?iso-8859-1?Q?caf=E9?= Suffix",
        "=?windows-1252?Q?Price_=80100?=",
    ]
    rust_hdrs = [outlook_imap_client._decode_header_text(h) for h in headers]

    folder_lines = [
        '(\\HasNoChildren) "/" "INBOX"',
        '(\\Junk) "/" "Junk Email"',
        '(\\HasNoChildren) "/" "Archive"',
        '(\\HasNoChildren) "/" Bulk',
    ]
    rust_folders = outlook_imap_client._select_imap_folders(folder_lines, outlook_imap_client.DEFAULT_FOLDERS)

    msg = EmailMessage()
    msg["From"] = "OpenAI <noreply@tm.openai.com>"
    msg["To"] = "Target@Hotmail.com, backup@outlook.com"
    msg["Subject"] = "=?utf-8?B?WW91ciBDaGF0R1BUIGNvZGUgaXMgNDgyOTEw?="
    msg["Message-ID"] = "<msg-482910@tm.openai.com>"
    msg["Date"] = "Sat, 04 Jul 2026 11:00:00 +0800"
    msg.set_content("Your code is 482910", subtype="plain")
    msg.add_alternative(
        "<html><style>.x{color:red}</style><script>000000</script><body>Code <b>482910</b> &amp; valid</body></html>",
        subtype="html",
    )
    raw_bytes = msg.as_bytes()
    raw_str = raw_bytes.decode("utf-8")

    rust_shape = outlook_imap_client.imap_message_to_graph_shape("Junk", b"42", raw_bytes)
    rust_cf = cfworker_client._decode_rfc822_body(raw_str)
    rust_cf_plain = cfworker_client._decode_rfc822_body("not an rfc822 message")

    monkeypatch.setattr(outlook_imap_client, "_NATIVE_DECODE_HEADER_TEXT", None)
    monkeypatch.setattr(outlook_imap_client, "_NATIVE_SELECT_IMAP_FOLDERS", None)
    monkeypatch.setattr(outlook_imap_client, "_NATIVE_PARSE_IMAP_RFC822", None)
    monkeypatch.setattr(cfworker_client, "_NATIVE_DECODE_RFC822_BODY", None)

    py_hdrs = [outlook_imap_client._decode_header_text(h) for h in headers]
    py_folders = outlook_imap_client._select_imap_folders(folder_lines, outlook_imap_client.DEFAULT_FOLDERS)
    py_shape = outlook_imap_client.imap_message_to_graph_shape("Junk", b"42", raw_bytes)
    py_cf = cfworker_client._decode_rfc822_body(raw_str)
    py_cf_plain = cfworker_client._decode_rfc822_body("not an rfc822 message")

    assert rust_hdrs == py_hdrs
    assert rust_folders == py_folders
    assert rust_shape["subject"] == py_shape["subject"]
    assert rust_shape["from"] == py_shape["from"]
    assert rust_shape["toRecipients"] == py_shape["toRecipients"]
    assert rust_shape["receivedDateTime"] == py_shape["receivedDateTime"]
    assert rust_shape["body"]["content"].strip() == py_shape["body"]["content"].strip()
    assert rust_cf == py_cf
    assert rust_cf_plain == py_cf_plain
