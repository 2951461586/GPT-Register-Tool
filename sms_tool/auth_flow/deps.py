"""External dependencies of the auth_flow package, re-exported in one place.

Submodules reach these through ``deps`` (``from . import deps``) rather than
importing each name directly. A test then patches exactly one attribute --
``sms_tool.auth_flow.deps.request_with_retry`` -- and every caller sees it. A
direct ``from ..http_client import request_with_retry`` in a submodule would
bind the function at import time and make the patch silently ineffective (the
same defect ``docs/CONTEXT.md`` records for the payment-capability seam).
"""

from __future__ import annotations

from ..transport.auth_headers import auth_impersonate, nextauth_headers, openai_auth_headers
from ..transport.auth_state import fetch_client_auth_session_dump as _fetch_client_auth_session_dump
from ..config import current_config_data
from ..transport.http_client import (
    _retry_after_seconds,
    egress_key,
    mark_rate_limited as mark_registration_rate_limited,
    request_with_retry,
)
from ..transport.http_utils import (
    absolute_url as _absolute_url,
    cookie_presence as _cookie_presence,
    follow_continue_url as _follow_continue_url,
    json_or_raw as _json_or_raw,
    validate_email_otp as _validate_email_otp,
)
from ..mailbox.router import default_otp_timeout_for_provider, poll_email_otp
from ..proxy.entry import redact_proxy_url

__all__ = [
    "_absolute_url",
    "_cookie_presence",
    "_fetch_client_auth_session_dump",
    "_follow_continue_url",
    "_json_or_raw",
    "default_otp_timeout_for_provider",
    "egress_key",
    "mark_registration_rate_limited",
    "poll_email_otp",
    "_retry_after_seconds",
    "_validate_email_otp",
    "auth_impersonate",
    "current_config_data",
    "nextauth_headers",
    "openai_auth_headers",
    "redact_proxy_url",
    "request_with_retry",
]
