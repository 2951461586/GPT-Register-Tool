"""Compatibility shim: the mailbox record now lives in ``sms_tool.mailbox_vocab``."""

from __future__ import annotations

from ..mailbox_vocab.types import MailboxAccount as MailboxAccount

__all__ = ["MailboxAccount"]
