"""password_set flags for ``cli.build_parser``."""

import argparse


def register(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--set-password",
        action="store_true",
        help="Batch set/reset account passwords through the email-OTP protocol",
    )
    parser.add_argument(
        "--set-password-workers",
        type=int,
        default=None,
        help="Concurrent workers for --set-password (defaults to --workers)",
    )
    parser.add_argument(
        "--set-password-force",
        action="store_true",
        help="Also reset accounts that already have a stored password",
    )
    parser.add_argument(
        "--set-password-timeout",
        type=int,
        default=180,
        help="Per-account protocol timeout in seconds for --set-password",
    )
    parser.add_argument(
        "--set-password-otp-timeout",
        type=int,
        default=300,
        help="Mailbox OTP polling timeout in seconds for --set-password",
    )
