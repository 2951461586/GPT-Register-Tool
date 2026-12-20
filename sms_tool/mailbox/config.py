"""Mailbox configuration accessors and proxy resolution (split from ``mailbox/router.py``).

Split out of ``mailbox/router.py`` (2026-12-20 deep scan D7); the parent
module re-exports every name so the facade surface is unchanged.
"""

from __future__ import annotations

from ..config import ConfigInput
from ..config import current_config_data
from ..config import resolve_runtime_config
from ..kernel.paths import resolve_config_file
from ..providers import mailbox_cfworker
from ..providers import mailbox_gmail
from ..providers import mailbox_graph
from ..providers import mailbox_remail
from ..providers import outlook_imap_client
from collections.abc import Mapping
from curl_cffi import requests as curl_requests

CFG = None


def _config_data(runtime_config: ConfigInput = None) -> Mapping[str, object]:
    if runtime_config is not None:
        return resolve_runtime_config(runtime_config).data
    if isinstance(CFG, Mapping):
        return CFG
    return current_config_data()


def mailbox_email_config(runtime_config: ConfigInput = None):
    value = _config_data(runtime_config).get("email_registration", {})
    return value if isinstance(value, Mapping) else {}


def remail_enabled():
    return mailbox_remail.remail_enabled()


def _gmail_cfg():
    email_cfg = mailbox_email_config()
    _raw_gmail_cfg: object = email_cfg.get("gmail")
    gmail_cfg: dict = _raw_gmail_cfg if isinstance(_raw_gmail_cfg, dict) else {}
    return gmail_cfg


def _bool_like(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _gmail_enabled():
    cfg = _gmail_cfg()
    if "enabled" in cfg:
        return _bool_like(cfg.get("enabled"), False)
    return bool(str(cfg.get("email") or "").strip())


def otp_poll_interval():
    try:
        return max(1.0, float(mailbox_email_config().get("otp_poll_interval", 2)))
    except Exception:
        return 2.0


def _cfworker_cfg():
    return mailbox_cfworker._cfworker_cfg(mailbox_email_config())


def _cfworker_client(proxy=None):
    return mailbox_cfworker._cfworker_client(mailbox_email_config(), proxy=proxy)


def _normalize_mailbox_proxy(value):
    proxy = str(value or "").strip()
    if not proxy:
        return ""
    if "://" not in proxy:
        proxy = "http://" + proxy
    return proxy


def _coerce_int(value, default: int = 0) -> int:
    """``int(value or 0)`` with a tolerant fallback (same contract as geo/proxy_state)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def _configured_mailbox_proxy(runtime_config: ConfigInput = None):
    config = _config_data(runtime_config)
    email_cfg = mailbox_email_config(runtime_config)
    proxy_value = config.get("proxy")
    _raw_proxy_cfg: object = proxy_value
    proxy_cfg: Mapping = _raw_proxy_cfg if isinstance(_raw_proxy_cfg, Mapping) else {}
    return _normalize_mailbox_proxy(
        config.get("mailbox_proxy")
        or email_cfg.get("mailbox_proxy")
        or proxy_cfg.get("mailbox_proxy")
        or proxy_cfg.get("mailbox")
    )


def resolve_mailbox_proxy(proxy=None, runtime_config: ConfigInput = None):
    return _configured_mailbox_proxy(runtime_config) or _normalize_mailbox_proxy(proxy)


def mailbox_proxy_candidates(proxy=None, runtime_config: ConfigInput = None):
    """Build ordered mailbox routes with the operation proxy as a failover.

    The mailbox proxy remains authoritative for normal traffic.  When it
    drops an upstream connection, provider pollers may move to the operation
    proxy instead of retrying the same dead local route for the full OTP wait.
    """
    config = _config_data(runtime_config)
    email_cfg = mailbox_email_config(runtime_config)
    _raw_proxy_cfg: object = config.get("proxy")
    proxy_cfg: Mapping = _raw_proxy_cfg if isinstance(_raw_proxy_cfg, Mapping) else {}
    values = []
    # Optional canonical lane (``proxy.lanes.mailbox``) is authoritative when
    # present; absent, the legacy mailbox keys below are used unchanged.
    from ..proxy.routing import canonical_lane_pool, legacy_mailbox_proxy_candidates

    canonical = canonical_lane_pool(config, "mailbox")
    if canonical:
        values = list(canonical)
        fallback_enabled = email_cfg.get("mailbox_proxy_fallback_to_operation_proxy", True)
        if isinstance(fallback_enabled, str):
            fallback_enabled = fallback_enabled.strip().lower() not in {"0", "false", "no", "off"}
        if fallback_enabled:
            operation = _normalize_mailbox_proxy(proxy)
            if operation and operation not in values:
                values.append(operation)
        return values
    values = legacy_mailbox_proxy_candidates(config, operation_proxy=proxy)
    return values or [_normalize_mailbox_proxy(proxy)]


def _default_nb_register_token_file():
    return str(resolve_config_file(None))


def _configured_token_file(value):
    """Resolve ``email_registration.token_file`` (relative means: config directory)."""
    text = str(value or "").strip()
    return str(resolve_config_file(text)) if text else ""


def _ms_oauth_refresh(mailbox, proxy=None, scope_override=None):
    mailbox_graph.curl_requests = curl_requests
    return mailbox_graph.ms_oauth_refresh(mailbox, mailbox_email_config(), proxy=proxy, scope_override=scope_override)


def _gmail_oauth_refresh(mailbox, proxy=None, scope_override=None):
    return mailbox_gmail.refresh_gmail_access_token(mailbox, _gmail_cfg(), proxy=proxy, scope_override=scope_override)


def email_otp_settle_seconds():
    try:
        cfg = mailbox_email_config()
        if "otp_settle_seconds" in cfg:
            return max(0.0, float(cfg.get("otp_settle_seconds", 0)))
        return max(0.0, float(cfg.get("cfworker_otp_settle_seconds", 3)))
    except Exception:
        return 3.0


def _outlook_imap_enabled():
    cfg = mailbox_email_config()
    value = cfg.get("outlook_imap_enabled", True)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _outlook_imap_folders():
    cfg = mailbox_email_config()
    configured = cfg.get("outlook_imap_folders")
    if isinstance(configured, str) and configured.strip():
        return [part.strip() for part in configured.split(",") if part.strip()]
    if isinstance(configured, list):
        return [str(part).strip() for part in configured if str(part).strip()]
    return list(outlook_imap_client.DEFAULT_FOLDERS)


def _gmail_imap_enabled():
    cfg = _gmail_cfg()
    if "imap_enabled" in cfg:
        return _bool_like(cfg.get("imap_enabled"), True)
    return True


def _gmail_imap_folders():
    cfg = _gmail_cfg()
    configured = cfg.get("imap_folders")
    if isinstance(configured, str) and configured.strip():
        return [part.strip() for part in configured.split(",") if part.strip()]
    if isinstance(configured, list):
        return [str(part).strip() for part in configured if str(part).strip()]
    return list(mailbox_gmail.DEFAULT_IMAP_FOLDERS)


def _gmail_imap_host():
    return (
        str(_gmail_cfg().get("imap_host") or mailbox_gmail.DEFAULT_IMAP_HOST).strip() or mailbox_gmail.DEFAULT_IMAP_HOST
    )


def _gmail_imap_port():
    try:
        return int(_gmail_cfg().get("imap_port") or mailbox_gmail.DEFAULT_IMAP_PORT)
    except Exception:
        return mailbox_gmail.DEFAULT_IMAP_PORT


def _cfworker_otp_settle_seconds():
    return mailbox_cfworker._cfworker_otp_settle_seconds(mailbox_email_config())


def _cfworker_poll_proxy_enabled():
    return mailbox_cfworker._cfworker_poll_proxy_enabled(mailbox_email_config())


def _cfworker_direct_fallback_enabled():
    return mailbox_cfworker._cfworker_direct_fallback_enabled(mailbox_email_config())
