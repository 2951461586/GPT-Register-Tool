"""payment flags for ``cli.build_parser``."""

import argparse

from ..payment.catalog import PAYMENT_CATALOG


def _payment_method_choices() -> tuple[str, ...]:
    return tuple(PAYMENT_CATALOG.aliases)


def _payment_proxy_countries() -> list[str]:
    codes: list[str] = []
    for group in (
        PAYMENT_CATALOG.stage_countries,
        PAYMENT_CATALOG.checkout_countries,
        PAYMENT_CATALOG.approve_countries,
        tuple(method.country for method in PAYMENT_CATALOG.methods.values()),
    ):
        for code in group:
            if code and code not in codes:
                codes.append(code)
    return codes


PAYMENT_PROXY_COUNTRIES = _payment_proxy_countries()


def _register_quota_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--extract-server-quota",
        action="store_true",
        help="Query remaining CDK quota from the external paylink server (GET /api/cdk) and print JSON",
    )
    parser.add_argument(
        "--seashore-quota",
        action="store_true",
        help="Sign in to the Seashore publisher API with the configured CDK and print quota JSON",
    )


def register(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--payment-method",
        "--payment-link-method",
        choices=_payment_method_choices(),
        default=None,
        help="Protocol payment-link method",
    )
    parser.add_argument(
        "--extract-payment-link",
        action="store_true",
        help="Extract a protocol payment link through the unified manager",
    )
    _register_quota_args(parser)
    parser.add_argument(
        "--payment-batch-id", default=None, help="Batch ID; reused only together with --payment-resume-checkpoint"
    )
    parser.add_argument(
        "--payment-resume-checkpoint",
        action="store_true",
        help="Explicitly resume matching accounts from an existing payment batch checkpoint",
    )
    parser.add_argument(
        "--no-jit-at-refresh", action="store_true", help="Probe the saved AT but do not run email OTP OAuth on HTTP 401"
    )
    parser.add_argument(
        "--payment-relogin-mode",
        choices=["auto", "web_session", "chatgpt_email_otp", "codex_oauth", "browser_session"],
        default=None,
        help="AT recovery strategy on HTTP 401: auto (default), web_session (session-cookie replay, fastest, no OTP/mail), chatgpt_email_otp, codex_oauth, browser_session",
    )
    parser.add_argument(
        "--payment-probe-only",
        action="store_true",
        help="Create Checkout and run Stripe capability detection without creating a payment method",
    )
    parser.add_argument(
        "--payment-matrix",
        default=None,
        help="Payment eligibility matrix as JSON text/path; defaults to protocol_payments.matrix",
    )
    parser.add_argument(
        "--payment-canary", type=int, default=0, help="Limit a payment batch to the first N unique accounts"
    )
    parser.add_argument(
        "--payment-retries", type=int, default=3, help="Retries for classified transient payment failures"
    )
    parser.add_argument("--payment-token-map", default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--checkout-country",
        "--billing-country",
        dest="checkout_country",
        default=None,
        help="Hosted/UPI checkout billing country/currency, e.g. US or JP",
    )
    parser.add_argument("--payment-country", default=None, help="UPI local payment-method country, e.g. IN")
    parser.add_argument("--checkout-proxy", default=None, help="Stage 1 proxy for checkout (JP/TH exit)")
    parser.add_argument("--checkout-proxy-pool", default="", help="Checkout proxy pool; comma or newline separated")
    parser.add_argument(
        "--provider-proxy", default=None, help="Stage 2 proxy for Stripe init/PM/confirm (target country exit)"
    )
    parser.add_argument(
        "--stripe-init-proxy", default=None, help="Explicit Stripe init proxy (falls back to provider proxy)"
    )
    parser.add_argument("--payment-method-proxy", default=None, help="Explicit payment-method creation proxy")
    parser.add_argument("--confirm-proxy", default=None, help="Explicit Stripe confirm proxy")
    parser.add_argument("--approve-proxy", default=None, help="Stage 3 proxy for ChatGPT approve (target country exit)")
    parser.add_argument("--approve-proxy-pool", default="", help="Approve proxy pool; comma or newline separated")
    parser.add_argument("--redirect-proxy", default=None, help="Explicit final provider redirect proxy")
    parser.add_argument(
        "--promotion-proxy",
        default=None,
        help="Promotion-update proxy (promo-eligible region exit, e.g. VN/TH) for /checkout/update to make the checkout 0-due",
    )
    parser.add_argument(
        "--checkout-proxy-country",
        choices=PAYMENT_PROXY_COUNTRIES,
        default=None,
        help="Rotate checkout proxy credentials to this exit country",
    )
    parser.add_argument(
        "--approve-proxy-country",
        choices=PAYMENT_PROXY_COUNTRIES,
        default=None,
        help="Rotate approve proxy credentials to this exit country",
    )
    parser.add_argument(
        "--promotion-proxy-country",
        "--update-proxy-country",
        dest="promotion_proxy_country",
        choices=PAYMENT_PROXY_COUNTRIES,
        default=None,
        help="Rotate checkout/update proxy credentials to this exit country",
    )
    parser.add_argument(
        "--auto-proxy-country",
        action="store_true",
        help="Let the payment router probe each proxy and match the backend-required exit country",
    )
    parser.add_argument(
        "--test-payment-proxies", action="store_true", help="Probe checkout/approve/update proxy exits and print JSON"
    )
    parser.add_argument("--no-require-zero", action="store_true", help="Allow non-zero amount (default: require 0)")
    parser.add_argument(
        "--session-token",
        default=None,
        help=(
            "ChatGPT __Secure-next-auth.session-token for the UPI lane. The Checkout is a same-site action: "
            "without the session cookies the access token was issued with it answers 400 unusual activity"
        ),
    )
    parser.add_argument(
        "--device-id",
        default=None,
        help="oai-did (device UUID) for the UPI lane; derived from --session-token's account when omitted",
    )
    parser.add_argument(
        "--require-ba-token",
        action="store_true",
        help="Require a PayPal BA approve URL/token; fail instead of returning hosted fallback",
    )
    parser.add_argument(
        "--blik-code", default=None, help="Six-digit BLIK code; supplying it explicitly executes the BLIK payment"
    )
    parser.add_argument(
        "--team-workspace-name",
        default="MyTeam",
        help="Workspace name for --payment-method team_trial hosted checkout (default: MyTeam)",
    )
    parser.add_argument(
        "--team-seat-quantity",
        type=int,
        default=5,
        help="Seat count for --payment-method team_trial (2..5, default: 5)",
    )
    parser.add_argument(
        "--skip-team-eligibility-check",
        action="store_true",
        help="Skip read-only team-1-month-free coupon pre-check before creating Team checkout link",
    )
    _register_protocol_card_args(parser)


def _register_protocol_card_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--protocol-card-quote",
        action="store_true",
        help="Read-only Stripe Hosted Checkout quote (init + billing/tax sync) for a cs_ checkout URL",
    )
    parser.add_argument(
        "--protocol-card-pay",
        action="store_true",
        help="Execute non-CAPTCHA Stripe Hosted (cs_) or Custom (oaics_) protocol card payment (card from --card-file or GPT_CARD_JSON)",
    )
    parser.add_argument(
        "--checkout-url",
        default=None,
        help="Stripe Hosted (cs_...) or ChatGPT Custom (oaics_...) checkout URL or session ID",
    )
    parser.add_argument(
        "--stripe-publishable-key",
        default=None,
        help="Stripe publishable key (pk_live_... / pk_test_...) for --protocol-card-quote / --protocol-card-pay; defaults to the shared Stripe publishable key",
    )
    parser.add_argument(
        "--payment-method-id",
        default=None,
        help="Pre-tokenized Stripe PaymentMethod ID (pm_...) to reuse in --protocol-card-pay",
    )
    parser.add_argument(
        "--card-file",
        default=None,
        help="Path to local JSON file with card fields (number, exp_month, exp_year, cvc); falls back to GPT_CARD_JSON",
    )
    parser.add_argument(
        "--checkout-plan",
        default=None,
        help="Plan whose catalog price guards --protocol-card-pay (checkout_pricing_config for the billing country)",
    )
    parser.add_argument(
        "--protocol-read-only",
        action="store_true",
        help="Inspect/reconcile an existing oaics_ custom checkout without submitting payment",
    )
    parser.add_argument(
        "--payment-operation",
        nargs="+",
        default=None,
        metavar="ARG",
        help=(
            "Payment idempotency ledger: `--payment-operation list` prints every record "
            "(status, replay_blocked, error_code); `--payment-operation resolve <id> <paid|failed>` "
            "closes one record after a manual check of the provider side"
        ),
    )
    parser.add_argument(
        "--payment-operation-note",
        default=None,
        help="Operator note stored on the record resolved by --payment-operation",
    )
    parser.add_argument(
        "--protocol-auto-3ds",
        action="store_true",
        help="Submit the 3DS device fingerprint for a requires_action intent instead of stopping at challenge_required",
    )
    parser.add_argument(
        "--upgrade-plan",
        default=None,
        help="Preview a subscription upgrade (proration) to this plan; submit only with --upgrade-confirm",
    )
    parser.add_argument(
        "--upgrade-confirm",
        action="store_true",
        help="Actually submit --upgrade-plan (charges the default card the prorated difference)",
    )
    parser.add_argument(
        "--buy-credits",
        type=int,
        default=None,
        help="Create a Codex-credit checkout for this quantity (multiple of 250); quote only",
    )
    parser.add_argument(
        "--redeem-plan",
        default=None,
        help="Create the promo-free paid checkout (direct_purchase_redirect) for this plan; quote only",
    )
    parser.add_argument(
        "--create-plan-checkout",
        default=None,
        metavar="PLAN",
        help="Create the subscription checkout link (cs_/oaics_) for this plan: plus / go / pro_lite / pro / pro_max / team",
    )
    parser.add_argument(
        "--plan-promo",
        action="store_true",
        help="Attach the Plus trial promo campaign to --create-plan-checkout",
    )
