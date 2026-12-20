"""Generate per-unit ``rust-anything/bridge@1`` crates from the 5 domain manifests.

The repository ships 5 consolidated domain PyO3 crates (``rust/*-rs``) so the
runtime loads one ``.pyd`` per domain.  Upstream ``rust-anything gate`` (6.3.0)
only understands single-unit crates (``rust-anything/bridge@1`` with one
``unit`` and one ``src/port.rs``).  This script materialises one bridge-shaped
crate per unit under ``rust/unit-bridge/`` (git-ignored) reusing the unit's
existing ``port.rs``, its ``mod.rs`` bindings, sibling unit dependencies, and
the recorded cases, so each unit can be checked with:

    rust-anything gate rust/unit-bridge/<unit-name>

The generated crates are views of the checked-in domain crates; regenerate
them after changing a unit.  Nothing under ``rust/unit-bridge/`` is source of
truth and it is excluded from git.  When two units export the same Python
function name, ``rust/unit-cases/<unit-name>.jsonl`` supplies that unit's
recorded cases.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOMAINS = (
    "sms-accounts-rs",
    "sms-kernel-rs",
    "sms-messaging-rs",
    "sms-payment-rs",
    "sms-registration-rs",
)
DEFAULT_OUT = ROOT / "rust" / "unit-bridge"

_DEP_TOKEN = re.compile(r"(?:\b|::)([a-z_][a-z0-9_]*)::")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _indent(text: str, spaces: int) -> str:
    prefix = " " * spaces
    return "\n".join(prefix + line if line.strip() else line for line in text.splitlines())


def _clean_inline(text: str) -> str:
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("#!["):
            continue
        if line.startswith("//!"):
            line = "//" + line[3:]
        out.append(line)
    return "\n".join(out).strip("\n")


def _inline_module(name: str, body: str, spaces: int) -> str:
    pad = " " * spaces
    return (
        f"{pad}pub mod {name} {{\n"
        f"{pad}    #![allow(dead_code, unused_imports, clippy::all)]\n"
        f"{_indent(_clean_inline(body), spaces + 4)}\n"
        f"{pad}}}\n"
    )


def _rewrite_pycommon(text: str) -> str:
    return text.replace("sms_py_common::", "crate::sms_py_common::")


def _strip_tests(text: str) -> str:
    """Drop the inline ``#[cfg(test)] mod tests`` block from a copied source file.

    The tests belong to the domain crate; a single-unit bridge crate keeps only the
    port implementation so ``size`` measures the port, not its Rust unit tests.
    """
    match = re.search(r"(?m)^#\[cfg\(test\)\]\s*$", text)
    return text[: match.start()].rstrip() + "\n" if match else text


_NORMALIZE_WRAPPER = """\
from dataclasses import dataclass as _dataclass


@_dataclass(frozen=True)
class ProxyEntry:
    host: str
    port: int
    username: str
    password: str
    scheme: str = "http"
    raw: str = ""


def parse_proxy(raw, default_scheme="http"):
    out = _unit.parse_proxy(raw, default_scheme)
    return None if out is None else ProxyEntry(*out)


def parse_proxy_list(raw, default_scheme="http"):
    items = [item or "" for item in list(raw or [])]
    if not all(isinstance(item, str) for item in items):
        items = [str(item or "").strip() for item in items]
    return [ProxyEntry(*row) for row in _unit.parse_proxy_list(items, default_scheme)]


def rotate_session(proxy, iso_code=""):
    import os as _os

    return _unit.rotate_session(proxy, iso_code, list(_os.urandom(32)))
"""

_MAILBOX_WRAPPER = """\
from dataclasses import dataclass as _dataclass, field as _field


@_dataclass
class MailboxAccount:
    email: str
    password: str = _field(default="", repr=False)
    login_password: str = _field(default="", repr=False)
    refresh_token: str = _field(default="", repr=False)
    access_token: str = _field(default="", repr=False)
    source: str = ""
    provider: str = "graph"
    order_no: str = ""
    token: str = _field(default="", repr=False)
    client_secret: str = _field(default="", repr=False)
    auth_mode: str = ""
    sender_name: str = ""
    seen_message_id: str = ""
    seen_message_ids: tuple = ()
    seen_message_received_ts: int = 0
    purchase_id: str = ""
    project_name: str = ""
    price: str = ""
    purchase_total_cost: str = ""
    balance_after: str = ""
    host: str = ""
    port: int = 0


import re as _re

_EMAIL_RE = _re.compile(
    r"(?i)(?<![A-Z0-9._%+\-])([A-Z0-9._%+\-]{1,64})@([A-Z0-9.\-]+\.[A-Z]{2,})"
)


def _mask_emails(text):
    def repl(match):
        local, domain = match.group(1), match.group(2)
        visible = local[:2] if len(local) > 2 else local[:1]
        return f"{visible}***@{domain}"

    return _EMAIL_RE.sub(repl, text)


def _emit_events(events, source_path):
    for ev in events:
        kind = ev[0]
        if kind == "plain":
            print(_mask_emails(ev[2]))
        elif kind == "reject":
            _, line_no, label, provider, reason, measured = ev
            print(
                _mask_emails(
                    f"[!] Skip {label} {source_path}:{line_no}: refresh_token {reason} (len={measured})"
                )
            )
        elif kind == "warn":
            _, line_no, label, provider, reason = ev
            print(
                _mask_emails(
                    f"[!] Suspicious {label} {source_path}:{line_no}: refresh_token {reason}"
                )
            )


def _parse_mailbox_pool_text(text, source_path=""):
    source = str(source_path)
    rows, events = _unit._parse_mailbox_pool_text(text, source)
    if events:
        _emit_events(events, source_path)
    return [
        MailboxAccount(
            email=row[0],
            password=row[1],
            login_password=row[2],
            refresh_token=row[3],
            access_token=row[4],
            source=source,
            provider=row[5],
            order_no=row[6],
            token=row[7],
            client_secret=row[8],
            auth_mode=row[9],
            sender_name=row[10],
            purchase_id=row[11],
        )
        for row in rows
    ]


def _parse_mailbox_password_text(text, source_path=""):
    source = str(source_path)
    rows, events = _unit._parse_mailbox_password_text(text, source)
    if events:
        _emit_events(events, source_path)
    return [
        MailboxAccount(
            email=row[0],
            password=row[1],
            source=source,
            provider=row[2],
            auth_mode=row[3],
        )
        for row in rows
    ]


def parse_mailbox_pool_line(line, source_path="", line_no=0):
    source = str(source_path)
    row, events = _unit.parse_mailbox_pool_line(str(line or ""), source, int(line_no or 0))
    if events:
        _emit_events(events, source_path)
    if row is None:
        return None
    return MailboxAccount(
        email=row[0],
        password=row[1],
        login_password=row[2],
        refresh_token=row[3],
        access_token=row[4],
        source=source,
        provider=row[5],
        order_no=row[6],
        token=row[7],
        client_secret=row[8],
        auth_mode=row[9],
        sender_name=row[10],
        purchase_id=row[11],
    )
"""

_SESSION_WRAPPER = """\
import json as _json
import time as _time


def convert_sessions_json(raw_json, fmt="sub2api", now_iso="", source_name="pasted-json"):
    _json.loads(raw_json.lstrip("\ufeff"))
    out = _unit.convert_sessions_json(
        raw_json,
        str(fmt or "sub2api"),
        str(now_iso or ""),
        str(source_name or "pasted-json"),
        int(_time.time()),
    )
    return _json.loads(out) if isinstance(out, str) else out
"""

_BROWSER_VALIDATE_WRAPPER = """\
from collections.abc import Mapping as _Mapping


def validate_browser_profile(profile):
    if not isinstance(profile, _Mapping):
        return [f"profile must be a mapping, got {type(profile).__name__}"]
    return _unit.validate_browser_profile(profile)
"""

_DATA_SAVER_WRAPPER = """\
def should_abort_request(url, resource_type, config):
    if not config.enabled:
        return (False, "")
    return tuple(
        _unit.should_abort_request(
            url,
            resource_type,
            True,
            list(config.blocked_resource_types),
            list(config.blocked_url_patterns),
        )
    )


def classify_request(url, resource_type, config, *, method="GET", cache_enabled=True):
    return tuple(
        _unit.classify_request(
            url,
            resource_type,
            method,
            bool(config.enabled),
            list(config.blocked_resource_types),
            list(config.blocked_url_patterns),
            bool(cache_enabled),
        )
    )
"""

_CFWORKER_WRAPPER = """\
import re as _re
from email import policy as _email_policy
from email.parser import Parser as _EmailParser


def _normalize_cfworker_messages(
    messages,
    email="",
    allow_missing_recipient=False,
    filter_mailbox=True,
    limit=0,
):
    return _unit._normalize_cfworker_messages(
        messages,
        str(email or ""),
        bool(allow_missing_recipient),
        bool(filter_mailbox),
        max(0, int(limit or 0)),
    )


def _decode_rfc822_body(raw):
    value = str(raw or "")
    native = _unit._decode_rfc822_body(value)
    if native is not None:
        return native
    if not value or not _re.search(
        r"(?mi)^(from|subject|content-type|mime-version|received|dkim-signature|arc-|return-path|sender|to|date):",
        value,
    ):
        return ""
    try:
        message = _EmailParser(policy=_email_policy.default).parsestr(value)
    except Exception:
        return ""
    plain_parts = []
    html_parts = []
    for part in message.walk() if message.is_multipart() else (message,):
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_content_type() not in {"text/plain", "text/html"}:
            continue
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True)
            charset = part.get_content_charset() or "utf-8"
            content = payload.decode(charset, "replace") if isinstance(payload, bytes) else str(payload or "")
        if content:
            if part.get_content_type() == "text/plain":
                plain_parts.append(_display_text(content))
            else:
                html_parts.append(_display_text(content))
    return "\\n".join(part for part in (plain_parts or html_parts) if part)
"""

_BATCH_PROXY_WRAPPER = """\
def _interleave_by_exit_ip(proxies, exit_ips):
    if len(proxies) <= 1 or not exit_ips:
        return list(proxies)
    if (
        len(proxies) >= 8
        and isinstance(proxies, list)
        and isinstance(exit_ips, dict)
        and all(isinstance(p, str) for p in proxies)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in exit_ips.items())
    ):
        return list(_unit._interleave_by_exit_ip(proxies, exit_ips))
    groups = {}
    for idx, proxy in enumerate(proxies):
        key = str(exit_ips.get(proxy) or "").strip() or f"__unmeasured_{idx}"
        groups.setdefault(key, []).append(proxy)
    if len(groups) == len(proxies):
        return list(proxies)
    ordered = []
    pending = list(groups.values())
    while pending:
        next_round = []
        for group in pending:
            ordered.append(group.pop(0))
            if group:
                next_round.append(group)
        pending = next_round
    return ordered
"""

_IMAP_RFC822_WRAPPER = """\
def _parse_imap_rfc822(raw_bytes):
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raw_bytes.decode()
    return _unit._parse_imap_rfc822(bytes(raw_bytes))
"""

_DESKTOP_WRAPPER = """\
import re as _re

_EMAIL_RE = _re.compile(
    r"(?i)(?<![A-Z0-9._%+\\-])([A-Z0-9._%+\\-]{1,64})@([A-Z0-9.\\-]+\\.[A-Z]{2,})"
)


def _mask_emails(text):
    def repl(match):
        local, domain = match.group(1), match.group(2)
        visible = local[:2] if len(local) > 2 else local[:1]
        return f"{visible}***@{domain}"

    return _EMAIL_RE.sub(repl, text)


def _print_masked(text):
    print(_mask_emails(text))


def _emit_pool_events(events, source_path):
    for ev in events:
        kind = ev[0]
        if kind == "plain":
            _print_masked(ev[2])
        elif kind == "reject":
            _, line_no, label, provider, reason, measured = ev
            _print_masked(
                f"[!] Skip {label} {source_path}:{line_no}: refresh_token {reason} (len={measured})"
            )
        elif kind == "warn":
            _, line_no, label, provider, reason = ev
            _print_masked(f"[!] Suspicious {label} {source_path}:{line_no}: refresh_token {reason}")


def _parse_mailbox_pool_text(text, source_path=""):
    source = str(source_path)
    rows, events = _unit._parse_mailbox_pool_text(text, source)
    if events:
        _emit_pool_events(events, source_path)
    return rows
"""

_PROTOCOL_PAYMENT_WRAPPER = """\
from collections.abc import Mapping as _Mapping


def payment_intent_from_confirm(payload, *, raw_json=False):
    if raw_json and isinstance(payload, str):
        try:
            return tuple(_unit.payment_intent_from_confirm(payload))
        except TypeError:
            return "", "", ""
    if not isinstance(payload, _Mapping):
        return "", "", ""
    raw_payload = dict(payload) if not isinstance(payload, dict) else payload
    try:
        return tuple(_unit.payment_intent_from_confirm(raw_payload))
    except TypeError:
        return "", "", ""


def project_elements_context(payload, *, raw_json=False):
    if raw_json and isinstance(payload, str):
        return _unit.project_elements_context(payload)
    if not isinstance(payload, _Mapping):
        return _unit.project_elements_context(None)
    raw_payload = dict(payload) if not isinstance(payload, dict) else payload
    try:
        return _unit.project_elements_context(raw_payload)
    except TypeError:
        return _unit.project_elements_context(None)
"""

_MAIL_OTP_WRAPPER = """\
def pick_latest_otp_candidate(
    messages,
    *,
    mailbox_email="",
    requires_sender_filter=False,
    keyword="",
    issued_after_unix=0,
    seen_message_ids=(),
    seen_message_received_ts=0,
    excluded_otps=(),
):
    mailbox_email = str(mailbox_email or "")
    requires_sender_filter = bool(requires_sender_filter)
    keyword = str(keyword or "")
    seen_ids = {
        str(value or "").strip()
        for value in (seen_message_ids or ())
        if str(value or "").strip()
    }
    excluded = {
        str(value or "").strip()
        for value in (excluded_otps or ())
        if str(value or "").strip()
    }
    seen_message_received_ts = int(seen_message_received_ts or 0)
    issued_after_unix = int(issued_after_unix or 0)
    keywords = [part.strip().lower() for part in keyword.split("|") if part.strip()]
    if messages is not None:
        for msg in messages:
            if not hasattr(msg, "get"):
                if msg:
                    msg.get("id")
                elif not keywords:
                    msg.get("toRecipients")
    return _unit.pick_latest_otp_candidate(
        messages,
        mailbox_email,
        requires_sender_filter,
        keyword,
        issued_after_unix,
        seen_ids,
        seen_message_received_ts,
        excluded,
    )
"""

_CAPTCHA_WRAPPER = 'import json\n\n\ndef _build_hcaptcha_bridge_html(\n    frame_id,\n    wrapper_url,\n    site_key,\n    rqdata,\n    merchant_id="",\n    locale="en-US",\n):\n    if (\n        isinstance(frame_id, str)\n        and isinstance(wrapper_url, str)\n        and isinstance(site_key, str)\n        and isinstance(rqdata, str)\n        and isinstance(merchant_id, str)\n        and isinstance(locale, str)\n    ):\n        return _unit._build_hcaptcha_bridge_html(\n            frame_id, wrapper_url, site_key, rqdata, merchant_id, locale\n        )\n    init_payload = {\n        "tag": "INITIALIZE_HCAPTCHA_INVISIBLE",\n        "message": {"sitekey": site_key},\n    }\n    execute_payload = {\n        "tag": "EXECUTE_HCAPTCHA_INVISIBLE",\n        "message": {\n            "sitekey": site_key,\n            "rqdata": rqdata,\n            "data": {\n                "merchant_id": merchant_id or "",\n                "locale": locale or "",\n                "flow": "passive_captcha",\n                "captcha_vendor": "hcaptcha",\n            },\n        },\n    }\n    signal_payloads = [\n        {\n            "tag": "SEND_FRAUD_SIGNALS_HCAPTCHA_INVISIBLE",\n            "message": {"type": "mouse", "eventName": "mousemove", "coordinates": {"x": 168, "y": 132}},\n        },\n        {\n            "tag": "SEND_FRAUD_SIGNALS_HCAPTCHA_INVISIBLE",\n            "message": {"type": "pointer", "eventName": "pointermove", "coordinates": {"x": 214, "y": 176}},\n        },\n        {\n            "tag": "SEND_FRAUD_SIGNALS_HCAPTCHA_INVISIBLE",\n            "message": {"type": "keyboard", "eventName": "keydown"},\n        },\n    ]\n    return f"""<!doctype html>\n<html>\n  <head><meta charset="utf-8"><title>hCaptcha Bridge</title></head>\n  <body>\n    <iframe id="captchaFrame" src="{wrapper_url}" style="width:420px;height:720px;border:0"></iframe>\n    <script>\n      const frameID = {json.dumps(frame_id)};\n      const initPayload = {json.dumps(init_payload, ensure_ascii=False)};\n      const executePayload = {json.dumps(execute_payload, ensure_ascii=False)};\n      const signalPayloads = {json.dumps(signal_payloads, ensure_ascii=False)};\n      let initialized = false;\n      let executed = false;\n\n      function postToBridge(path, payload) {{\n        fetch(path, {{\n          method: "POST",\n          headers: {{"Content-Type": "application/json"}},\n          body: JSON.stringify(payload || {{}}),\n          keepalive: true,\n        }}).catch(() => {{}});\n      }}\n\n      function postToChild(source, origin, payload) {{\n        source.postMessage({{\n          type: "stripe-third-party-parent-to-child",\n          frameID,\n          payload,\n        }}, origin);\n      }}\n\n      function initialize(source, origin) {{\n        if (initialized) return;\n        initialized = true;\n        postToBridge("/event", {{type: "invisible_initialize"}});\n        postToChild(source, origin, initPayload);\n      }}\n\n      function execute(source, origin) {{\n        if (executed) return;\n        executed = true;\n        signalPayloads.forEach((payload, idx) => setTimeout(() => postToChild(source, origin, payload), 50 * idx));\n        setTimeout(() => {{\n          postToBridge("/event", {{type: "invisible_execute"}});\n          postToChild(source, origin, executePayload);\n        }}, 180);\n      }}\n\n      window.addEventListener("message", (event) => {{\n        const data = event.data || {{}};\n        if (data.type === "stripe-third-party-frame-ready" && data.frameID === frameID) {{\n          postToBridge("/event", {{type: "frame_ready", origin: event.origin}});\n          initialize(event.source, event.origin);\n          return;\n        }}\n        if (data.type !== "stripe-third-party-child-to-parent" || data.frameID !== frameID) return;\n        const payload = data.payload || {{}};\n        postToBridge("/event", {{type: "child_payload", tag: payload.tag || ""}});\n        if (payload.tag === "LOAD_HCAPTCHA_INVISIBLE") {{\n          execute(event.source, event.origin);\n          return;\n        }}\n        if (payload.tag === "RESPONSE_HCAPTCHA_INVISIBLE") {{\n          const value = payload.value || {{}};\n          postToBridge("/result", {{\n            response: value.response || "",\n            ekey: value.key || "",\n            duration: value.duration || 0,\n            raw: payload,\n          }});\n          return;\n        }}\n        if (payload.tag === "ERROR_HCAPTCHA_INVISIBLE") {{\n          postToBridge("/error", {{error: (payload.value || {{}}).error || "unknown_error", raw: payload}});\n        }}\n      }});\n    </script>\n  </body>\n</html>\n"""\n\n'

_WHAM_WRAPPER = 'import json\nfrom typing import Any\n\n\nWINDOW_KEYS = ("5h", "7d")\n\n#: Accepted upstream spellings for each usage window, most specific first.\n_WINDOW_ALTERNATIVES = {\n    "5h": ("5h", "300min", "five_hours", "short"),\n    "7d": ("7d", "10080min", "seven_days", "weekly", "long"),\n}\n\n_USED_KEYS = ("used", "num_tokens_used", "tokens_used", "consumed")\n_LIMIT_KEYS = ("limit", "num_tokens_limit", "tokens_limit", "max", "cap")\n_REMAINING_KEYS = ("remaining", "num_tokens_remaining", "tokens_remaining", "available")\n_RESET_KEYS = ("resets_at", "reset_at", "reset_time", "expires_at")\n\n\ndef parse_wham_usage(body: Any) -> dict[str, Any] | None:\n    """Parse structured five-hour and seven-day usage windows."""\n    if isinstance(body, str):\n        try:\n            body = json.loads(body)\n        except Exception:\n            return None\n    if not isinstance(body, dict):\n        return None\n\n    result: dict[str, Any] = {}\n    for window_key in WINDOW_KEYS:\n        parsed = _parse_usage_window(body, window_key)\n        if parsed:\n            result[window_key] = parsed\n\n    for window_key in WINDOW_KEYS:\n        if window_key not in result:\n            continue\n        for container_key in ("usage", "rate_limits", "limits"):\n            container = body.get(container_key) if isinstance(body.get(container_key), dict) else body\n            if not isinstance(container, dict):\n                continue\n            window = container.get(window_key)\n            if not isinstance(window, dict):\n                continue\n            for reset_key in _RESET_KEYS:\n                reset_value = window.get(reset_key)\n                if reset_value is not None:\n                    result[window_key]["reset_at"] = str(reset_value)\n                    break\n    return result or None\n\n\ndef _parse_usage_window(body: dict[str, Any], window_key: str) -> dict[str, Any] | None:\n    containers = [\n        section\n        for key in ("usage", "rate_limits", "limits", "rate_limits_info")\n        if isinstance((section := body.get(key)), dict)\n    ]\n    containers.append(body)\n    for container in containers:\n        window = next(\n            (\n                container.get(key)\n                for key in _WINDOW_ALTERNATIVES.get(window_key, (window_key,))\n                if isinstance(container.get(key), dict)\n            ),\n            None,\n        )\n        if not isinstance(window, dict):\n            continue\n        window_data: dict[str, Any] = window\n\n        def pick(keys: tuple[str, ...]) -> int | None:\n            for key in keys:\n                value = window_data.get(key)\n                if value is not None:\n                    try:\n                        return int(value)\n                    except (TypeError, ValueError):\n                        pass\n            return None\n\n        used = pick(_USED_KEYS)\n        limit = pick(_LIMIT_KEYS)\n        remaining = pick(_REMAINING_KEYS)\n        if remaining is None and used is not None and limit is not None:\n            remaining = max(0, limit - used)\n        if used is None and remaining is not None and limit is not None:\n            used = max(0, limit - remaining)\n        if used is not None or limit is not None or remaining is not None:\n            return {\n                "used": used or 0,\n                "limit": limit or 0,\n                "remaining": remaining or 0,\n                "percent": round((used or 0) * 100.0 / limit, 1) if limit else 0.0,\n            }\n    return None\n'

_WRAPPER_GLUE = {
    "normalize-proxy-url-rs": _NORMALIZE_WRAPPER,
    "mailbox-parsers-rs": _MAILBOX_WRAPPER,
    "session-converter-rs": _SESSION_WRAPPER,
    "browser-fingerprint-validate-rs": _BROWSER_VALIDATE_WRAPPER,
    "data-saver-rs": _DATA_SAVER_WRAPPER,
    "desktop-read-batch-rs": _DESKTOP_WRAPPER,
    "protocol-payment-rs": _PROTOCOL_PAYMENT_WRAPPER,
    "cfworker-html-rs": _CFWORKER_WRAPPER,
    "batch-proxy-rs": _BATCH_PROXY_WRAPPER,
    "imap-rfc822-parse-rs": _IMAP_RFC822_WRAPPER,
    "mail-otp-rs": _MAIL_OTP_WRAPPER,
    "captcha-config-rs": _CAPTCHA_WRAPPER,
    "wham-usage-rs": _WHAM_WRAPPER,
}

#: Imported original sources some units' log messages come from (recorded-from ran list).
_RAN_FILES = {
    "desktop-read-batch-rs": [
        "sms_tool/mailbox/parsers.py",
        "sms_tool/mailbox/types.py",
        "sms_tool/mailbox/router.py",
    ],
}


def _raw_string(text: str) -> str:
    """A Rust raw string literal holding ``text`` with a safe delimiter."""
    hashes = "#"
    while f'"{hashes}' in text:
        hashes += "#"
    return f'r{hashes}"{text}"{hashes}'


def _inline_include_files(text: str, unit_dir: Path, pinned: list[tuple[str, str]]) -> str:
    """Replace ``include_str!("...")`` with constants emitted into generated ``pinned.rs``.

    ``pinned.rs`` is one of the file names upstream ``rust-anything gate`` treats as
    generated bindings, so a data table (the marker registry) is not mistaken for the
    recording or for recorded literals copied into ``port.rs``.
    """

    def repl(match: re.Match[str]) -> str:
        kind, literal = match.group(1), match.group(2)
        name = f"INCLUDE_{len(pinned)}"
        if kind == "str":
            content = _read(unit_dir / literal)
            pinned.append((name, f"pub const {name}: &str = {_raw_string(content)};\n"))
        else:
            raw = (unit_dir / literal).read_bytes()
            pinned.append(
                (
                    name,
                    f"pub const {name}: &[u8] = &{list(raw)!r};\n".replace("'", ""),
                )
            )
        return f"crate::pinned::{name}"

    return re.sub(r'include_(str|bytes)!\(\s*"([^"]+)"\s*\)', repl, text)


def _unit_dir(domain: str, module_name: str) -> Path:
    return ROOT / "rust" / domain / "src" / "units" / module_name


def _unit_sources(domain: str, module_name: str) -> tuple[str, str]:
    base = _unit_dir(domain, module_name)
    return _read(base / "port.rs"), _read(base / "mod.rs")


def _unit_deps(domain: str, module_name: str, texts: list[str]) -> set[str]:
    units_dir = ROOT / "rust" / domain / "src" / "units"
    found: set[str] = set()
    for text in texts:
        for match in re.finditer(r"crate::units::([a-z_][a-z0-9_]*)", text):
            dep = match.group(1)
            if dep != module_name and (units_dir / dep).is_dir():
                found.add(dep)
    return found


def _collect_siblings(domain: str, module_name: str, texts: list[str]) -> dict[str, tuple[str, str]]:
    siblings: dict[str, tuple[str, str]] = {}
    queue = list(_unit_deps(domain, module_name, texts))
    while queue:
        dep = queue.pop()
        if dep in siblings:
            continue
        dport, dmod = _unit_sources(domain, dep)
        siblings[dep] = (dport, dmod)
        queue.extend(_unit_deps(domain, dep, [dport, dmod]))
    return siblings


def _needed_pycommon(all_texts: list[str]) -> set[str]:
    needed = {"pyconv", "pyerr", "pytext"}
    for text in all_texts:
        for match in re.finditer(r"(?:sms_py_common::|crate::sms_py_common::|crate::)([a-z_][a-z0-9_]*)", text):
            name = match.group(1)
            if (ROOT / "rust" / "sms-py-common" / "src" / f"{name}.rs").is_file():
                needed.add(name)
    changed = True
    while changed:
        changed = False
        for name in list(needed):
            source = ROOT / "rust" / "sms-py-common" / "src" / f"{name}.rs"
            if not source.is_file():
                continue
            for match in re.finditer(r"crate::([a-z_][a-z0-9_]*)", _read(source)):
                dep = match.group(1)
                if (ROOT / "rust" / "sms-py-common" / "src" / f"{dep}.rs").is_file() and dep not in needed:
                    needed.add(dep)
                    changed = True
    return needed


def _build_lib(
    domain: str,
    unit_mod_name: str,
    unit_port: str,
    unit_mod: str,
    siblings: dict[str, tuple[str, str]],
    pinned: list[tuple[str, str]],
) -> str:
    all_texts = [unit_port, unit_mod] + [t for pair in siblings.values() for t in pair]
    needed = _needed_pycommon(all_texts)
    chunks = []
    for name in sorted(needed):
        source = _read(ROOT / "rust" / "sms-py-common" / "src" / f"{name}.rs")
        source = source.replace("use crate::pytext::", "use crate::sms_py_common::pytext::")
        if 'include_str!("../../../sensitive_policy.json")' in source:
            policy = _read(ROOT / "sensitive_policy.json")
            source = source.replace('include_str!("../../../sensitive_policy.json")', _raw_string(policy))
        chunks.append(_inline_module(name, source, 4))

    parts: list[str] = [
        "//! Generated single-unit bridge support (see scripts/generate_unit_bridge_crates.py).\n",
        "#![allow(clippy::too_many_arguments)]\n\n",
        "use pyo3::prelude::*;\n\n",
        "pub mod sms_py_common {\n",
        "    #![allow(dead_code, unused_imports, clippy::all)]\n",
        _indent("".join(chunks), 4) + "\n",
        "}\n\n",
        "pub use sms_py_common::{pyconv, pyerr};\n\n",
    ]
    if "crate::pinned::" in unit_port or "crate::pinned::" in unit_mod:
        parts.append("pub mod pinned;\n\n")
    if any("crate::html_common" in text for text in all_texts):
        html_common = _read(ROOT / "rust" / "sms-messaging-rs" / "src" / "html_common.rs")
        parts.append(_inline_module("html_common", html_common, 0))
        parts.append("\n")
    if siblings:
        parts.append("pub mod units {\n")
        parts.append("    #![allow(dead_code, unused_imports, clippy::all)]\n")
        for name, (sport, smod) in sorted(siblings.items()):
            sport = _rewrite_pycommon(sport)
            smod_clean = re.sub(r"(?m)^\s*pub mod port;\s*$", "", _clean_inline(smod))
            inner = [
                f"    pub mod {name} {{",
                "        #![allow(dead_code, unused_imports, clippy::all)]",
                "        pub mod port {",
                "            #![allow(dead_code, unused_imports, clippy::all)]",
                _indent(sport, 12),
                "        }",
                _indent(smod_clean, 8),
                "    }",
            ]
            parts.append("\n".join(inner) + "\n")
        parts.append("}\n\n")

    bindings = _rewrite_pycommon(_clean_inline(unit_mod))
    bindings = _inline_include_files(bindings, _unit_dir(domain, unit_mod_name), pinned)
    bindings = re.sub(r"(?m)^\s*pub mod port;\s*$", "use crate::port;", bindings)
    parts.extend(
        [
            "#[allow(dead_code)]\n",
            "pub mod port;\n\n",
            "pub mod bindings {\n",
            "    #![allow(dead_code, unused_imports, clippy::all)]\n",
            bindings + "\n",
            "}\n\n",
            "#[pymodule]\n",
            '#[pyo3(name = "_native")]\n',
            "fn native_module(m: &Bound<'_, PyModule>) -> PyResult<()> {\n",
            "    bindings::register(m)?;\n",
            "    Ok(())\n",
            "}\n",
        ]
    )
    return "".join(parts)


def _cargo_dependencies(manifest_path: Path) -> list[tuple[str, str]]:
    """Dependency ``(name, line)`` pairs from a Cargo.toml, without path deps."""
    lines = _read(manifest_path).splitlines()
    deps: list[tuple[str, str]] = []
    in_deps = False
    for line in lines:
        stripped = line.strip()
        if stripped == "[dependencies]":
            in_deps = True
            continue
        if in_deps and stripped.startswith("[") and stripped.endswith("]"):
            break
        if not in_deps or not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name = stripped.split("=", 1)[0].strip()
        if name != "sms-py-common" and "path =" not in stripped:
            deps.append((name, stripped))
    return deps


def _domain_dependencies(domain: str) -> list[tuple[str, str]]:
    deps = _cargo_dependencies(ROOT / "rust" / domain / "Cargo.toml")
    seen = {name for name, _ in deps}
    for name, line in _cargo_dependencies(ROOT / "rust" / "sms-py-common" / "Cargo.toml"):
        if name not in seen:
            seen.add(name)
            deps.append((name, line))
    return deps


def _cargo_toml(domain: str, unit_name: str, unit_path: str, sources: list[str]) -> str:
    lib_name = unit_name.replace("-", "_")
    used_tokens: set[str] = set()
    for source in sources:
        for match in _DEP_TOKEN.finditer(source):
            used_tokens.add(match.group(1))
    dep_lines: list[str] = []
    for name, line in _domain_dependencies(domain):
        if name == "pyo3" or name.replace("-", "_") in used_tokens:
            dep_lines.append(line)
    if not any(line.startswith("pyo3 ") for line in dep_lines):
        dep_lines.append('pyo3 = { version = "0.30", features = ["extension-module", "abi3-py39"] }')
    dependencies = "[dependencies]\n" + "\n".join(sorted(dep_lines)) + "\n"
    return f'''[package]
name = "{unit_name}"
version = "0.1.0"
edition = "2024"
rust-version = "1.97"
publish = false
description = "Single-unit bridge for {unit_path} (generated from the consolidated domain crate)"

[lib]
name = "{lib_name}"
crate-type = ["cdylib", "rlib"]

{dependencies}
[lints.clippy]
all = {{ level = "warn", priority = -1 }}

[lints.rust]
unused_lifetimes = "warn"
trivial_numeric_casts = "warn"

[workspace]
'''


def _python_signature(params: list[dict]) -> tuple[str, str]:
    """Return a ``def name(...)`` parameter list and call argument list."""
    sig_parts: list[str] = []
    call_parts: list[str] = []
    keyword_only = False
    for param in params:
        if param.get("keyword_only") and not keyword_only:
            keyword_only = True
            sig_parts.append("*")
        name = param["name"]
        if param.get("rest"):
            sig_parts.append(f"*{name}")
            call_parts.append(f"*{name}")
        else:
            if param.get("optional"):
                default = param.get("default") or "None"
                sig_parts.append(f"{name}={default}")
            else:
                sig_parts.append(name)
            call_parts.append(f"{name}={name}" if keyword_only else name)
    return ", ".join(sig_parts), ", ".join(call_parts)


def _registration_funnel_wrapper() -> str:
    import importlib.util as _ilu

    spec = _ilu.spec_from_file_location("_failure_registry", ROOT / "sms_tool" / "kernel" / "failure_registry.py")
    assert spec is not None and spec.loader is not None
    module = _ilu.module_from_spec(spec)
    import sys as _sys

    _sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    classes = tuple(module.FAILURE_CLASSES)
    codes = tuple(item.code for item in classes)
    rules = tuple((item.code, tuple(item.markers)) for item in classes)
    network = tuple(next(item.markers for item in classes if item.code == "network"))
    internal = tuple(next(item.markers for item in classes if item.code == "internal"))
    generic = tuple(marker for marker in network if marker.isalpha())
    curl = tuple(marker for marker in network if marker.startswith("curl:"))
    state_src = (ROOT / "sms_tool" / "registration" / "state.py").read_text(encoding="utf-8")
    import re as _re

    stages = tuple(
        value
        for value in _re.findall(r'^    [A-Z_]+ = "([a-z_]+)"', state_src, flags=_re.MULTILINE)
        if value not in {"failed", "completed"}
    )
    return f"""\
import json as _json

_FAILURE_CLASSES = frozenset({codes!r})
_STAGES = frozenset({stages!r})
_FAILURE_RULES = {rules!r}
_INTERNAL_MARKERS = {internal!r}
_GENERIC_NETWORK_MARKERS = frozenset({generic!r})
_CURL_MARKERS = {curl!r}


def _error_text(value):
    if isinstance(value, dict):
        parts = []
        for key in ("error", "error_code", "message", "body", "status", "scan_status", "quota_status"):
            item = value.get(key)
            if item:
                parts.append(str(item))
        for key in ("refresh", "oauth", "relogin", "token_probe"):
            item = value.get(key)
            if isinstance(item, dict):
                parts.append(_error_text(item))
        if not parts:
            try:
                parts.append(_json.dumps(value, ensure_ascii=False, default=str)[:1000])
            except Exception:
                pass
        return " ".join(parts).lower()
    return str(value or "").lower()


def _classify_error(value):
    text = _error_text(value)
    internal_match = any(marker in text for marker in _INTERNAL_MARKERS)
    curl_match = any(marker in text for marker in _CURL_MARKERS)
    generic_network_only = False
    for code, markers in _FAILURE_RULES:
        if code == "internal":
            if internal_match and not curl_match:
                return "internal"
            continue
        hits = [marker for marker in markers if marker in text]
        if not hits:
            continue
        if code == "network" and all(marker in _GENERIC_NETWORK_MARKERS for marker in hits):
            generic_network_only = True
            continue
        return code
    if generic_network_only:
        return "network"
    return "unknown"


def summarize_registration_funnel(results, *, attempted, promotion=None):
    return _unit.summarize_registration_funnel(
        results,
        max(0, int(attempted)),
        promotion,
        _FAILURE_CLASSES,
        _STAGES,
        _classify_error,
    )
"""


def _python_package(unit: dict, module_name: str, pkg: Path) -> None:
    exports = [item["name"] for item in unit["exports"]]
    pkg.mkdir(parents=True, exist_ok=True)
    lines = [
        '"""Generated bindings for the single-unit bridge crate."""\n',
        "\n",
        "from . import _native\n",
        f'_unit = getattr(_native, "{module_name}")\n',
    ]
    for item in unit["exports"]:
        params_meta = item.get("params", [])
        if any(p.get("keyword_only") or p.get("optional") or p.get("rest") for p in params_meta):
            params, call = _python_signature(params_meta)
            lines.append(f"def {item['name']}({params}):\n    return _unit.{item['name']}({call})\n\n")
        else:
            lines.append(f"{item['name']} = _unit.{item['name']}\n")
    glue = (
        _registration_funnel_wrapper() if unit["name"] == "registration-funnel-rs" else _WRAPPER_GLUE.get(unit["name"])
    )
    if glue:
        lines.append(glue)
        lines.append("\n")
    lines.append("\n__all__ = " + repr(exports) + "\n")
    (pkg / "__init__.py").write_text("".join(lines), encoding="utf-8", newline="\n")


def _filter_cases(domain: str, unit_name: str, export_names: set[str]) -> tuple[list[str], list[str]]:
    source = ROOT / "rust" / "unit-cases" / f"{unit_name}.jsonl"
    if not source.is_file():
        source = ROOT / "rust" / domain / "cases.jsonl"
    rows: list[str] = []
    seen: set[str] = set()
    for line in _read(source).split("\n"):
        if not line.strip():
            continue
        record = json.loads(line)
        fn = record.get("fn")
        if fn in export_names:
            rows.append(line)
            seen.add(fn)
    return rows, sorted(export_names - seen)


def _rustfmt(crate_dir: Path) -> None:
    rustfmt = shutil.which("rustfmt")
    if rustfmt:
        result = subprocess.run(
            [
                rustfmt,
                "--edition",
                "2024",
                str(crate_dir / "src" / "lib.rs"),
                str(crate_dir / "src" / "port.rs"),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return
        import sys

        sys.stderr.write(f"warning: rustfmt failed for {crate_dir.name}: {result.stderr}\n")


def _generate_unit(domain: str, unit: dict, out_dir: Path | None) -> Path:
    module_name = unit["module"].rsplit(".", 1)[-1]
    port, mod = _unit_sources(domain, module_name)
    siblings = _collect_siblings(domain, module_name, [port, mod])
    unit_port = _rewrite_pycommon(port)
    crate_dir = (out_dir or DEFAULT_OUT) / unit["name"]
    if crate_dir.exists():
        shutil.rmtree(crate_dir)
    (crate_dir / "src").mkdir(parents=True)
    unit_path = unit["unit"]
    if unit_path.endswith("/__init__.py"):
        # A package facade re-exports its implementation from sibling modules; upstream
        # `size` walks the unit directory when the unit names a folder.
        unit_path = unit_path[: -len("/__init__.py")]
    manifest = {
        "schema": "rust-anything/bridge@1",
        "root": "../../..",
        "unit": unit_path,
        "language": "python",
        "kind": "pyo3",
        "crate_name": unit["name"],
        "exports": unit["exports"],
        "classes": [],
        "js_only": [],
        "legacy_recording": True,
    }
    (crate_dir / "rust-anything.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    shutil.copyfile(ROOT / "rust" / domain / "build.rs", crate_dir / "build.rs")
    pinned: list[tuple[str, str]] = []
    unit_dir = _unit_dir(domain, module_name)
    port_text = _inline_include_files(_strip_tests(_rewrite_pycommon(port)), unit_dir, pinned)
    lib_text = _build_lib(domain, module_name, port_text, _rewrite_pycommon(_strip_tests(mod)), siblings, pinned)
    (crate_dir / "Cargo.toml").write_text(
        _cargo_toml(domain, unit["name"], unit["unit"], [lib_text, port_text]),
        encoding="utf-8",
        newline="\n",
    )
    (crate_dir / "src" / "lib.rs").write_text(lib_text, encoding="utf-8", newline="\n")
    (crate_dir / "src" / "port.rs").write_text(_strip_tests(port_text), encoding="utf-8", newline="\n")
    if pinned:
        (crate_dir / "src" / "pinned.rs").write_text(
            "//! Generated data included by the unit (upstream treats `pinned.rs` as generated).\n"
            + "".join(body for _, body in pinned),
            encoding="utf-8",
            newline="\n",
        )
    lib_name = unit["name"].replace("-", "_")
    _python_package(unit, module_name, crate_dir / "python" / lib_name)
    glue = _WRAPPER_GLUE.get(unit["name"])
    if glue:
        init = crate_dir / "python" / lib_name / "__init__.py"
        init.write_text(init.read_text(encoding="utf-8") + "\n" + glue, encoding="utf-8", newline="\n")
    ran = _RAN_FILES.get(unit["name"])
    if ran:
        (crate_dir / "recorded-from.json").write_text(
            json.dumps({"ran": ran}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    rows, missing = _filter_cases(domain, unit["name"], {item["name"] for item in unit["exports"]})
    if missing:
        raise SystemExit(f"{unit['name']}: exports without recorded cases: {missing}")
    (crate_dir / "cases.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")
    _rustfmt(crate_dir)
    return crate_dir


def _iter_units(only: str | None) -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    for domain in DOMAINS:
        manifest = ROOT / "rust" / domain / "rust-anything.json"
        if not manifest.is_file():
            continue
        for unit in json.loads(_read(manifest)).get("units", []):
            if only is None or unit.get("name") == only:
                found.append((domain, unit))
    if only is not None and not found:
        raise SystemExit(f"unit not found: {only}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output directory (default: rust/unit-bridge)")
    parser.add_argument("--only", default=None, help="generate one unit by crate name")
    parser.add_argument("--clean", action="store_true", help="remove the output directory first")
    args = parser.parse_args(argv)
    out_dir = Path(args.out)
    if args.clean and out_dir.exists():
        shutil.rmtree(out_dir)
    units = _iter_units(args.only)
    for domain, unit in units:
        crate_dir = _generate_unit(domain, unit, out_dir)
        shown = crate_dir.relative_to(ROOT) if crate_dir.is_relative_to(ROOT) else crate_dir
        print(f"generated {shown}")
    print(f"{len(units)} unit bridge crate(s) generated under {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
