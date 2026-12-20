"""Compatibility shim: quarantine now lives in ``sms_tool.mailbox_vocab.quarantine``."""

from __future__ import annotations

from ..mailbox_vocab.quarantine import (
    TRANSIENT_AUTH_INVALID_COOLDOWN_SECONDS as TRANSIENT_AUTH_INVALID_COOLDOWN_SECONDS,
    filter_quarantined_mailboxes as filter_quarantined_mailboxes,
    is_mailbox_quarantined as is_mailbox_quarantined,
    mailbox_relogin_allowed as mailbox_relogin_allowed,
    mark_mailbox_pool_repaired as mark_mailbox_pool_repaired,
    prune_quarantine_against_pool as prune_quarantine_against_pool,
    quarantine_path as quarantine_path,
    raise_if_mailbox_quarantined as raise_if_mailbox_quarantined,
    record_mailbox_auth_invalid as record_mailbox_auth_invalid,
    record_mailbox_endpoint_unavailable as record_mailbox_endpoint_unavailable,
)
