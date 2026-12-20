"""Compatibility shim: terminal mailbox errors now live in ``sms_tool.mailbox_vocab``."""

from __future__ import annotations

from ..mailbox_vocab.errors import (
    MailboxEndpointUnavailableError as MailboxEndpointUnavailableError,
    MailboxErrorDisposition as MailboxErrorDisposition,
    is_terminal_mailbox_error as is_terminal_mailbox_error,
    mailbox_error_disposition as mailbox_error_disposition,
)

__all__ = [
    "MailboxEndpointUnavailableError",
    "MailboxErrorDisposition",
    "is_terminal_mailbox_error",
    "mailbox_error_disposition",
]
