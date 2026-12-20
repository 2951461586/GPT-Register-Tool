"""Neutral mailbox vocabulary: account record, errors, OTP parsing, quarantine.

Split out of ``sms_tool/mailbox/`` (2026-12-20 deep scan D8) so providers
(which need these types) no longer import the ``mailbox`` package at module
scope, breaking the ``mailbox <-> providers`` directory-pair cycle.  Every old
``sms_tool.mailbox.*`` import path still resolves through thin re-export shims.
"""
