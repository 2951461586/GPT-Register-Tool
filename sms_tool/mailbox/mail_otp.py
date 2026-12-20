"""Compatibility shim: OTP parsing now lives in ``sms_tool.mailbox_vocab.mail_otp``.

Public names are re-exported eagerly; ``_``-prefixed names resolve lazily
through ``__getattr__`` so this shim is not a private consumer of the watched
``mail_otp`` hub (scripts/mailbox_private_import_ratchet.py).
"""

from __future__ import annotations

from typing import Any

from ..mailbox_vocab.mail_otp import (
    OTP_RE as OTP_RE,
    candidate_is_newer as candidate_is_newer,
    email_otp_candidate as email_otp_candidate,
    extract_otp_from_text as extract_otp_from_text,
    load_native_module as load_native_module,
    message_id as message_id,
    message_received_ts as message_received_ts,
    pick_latest_otp_candidate as pick_latest_otp_candidate,
    requires_openai_sender_filter as requires_openai_sender_filter,
)


def __getattr__(name: str) -> Any:
    from ..mailbox_vocab import mail_otp as _impl

    return getattr(_impl, name)
