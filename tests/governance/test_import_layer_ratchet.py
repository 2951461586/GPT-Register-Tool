"""Tests for scripts/import_layer_ratchet.py.

Layers, in increasing order of "does it actually protect anything":

1. **The resolver, both directions** -- an import resolver that returns nothing
   (or everything) manufactures false confidence. The synthetic fixture tree
   pins absolute vs relative vs package-relative vs same-directory vs delayed
   vs wildcard vs prose, and the exact edge count for each.
2. **The package-relative regression** -- reading ``sms_tool/upi_link/__init__.py``
   as belonging to ``sms_tool`` rather than ``sms_tool/upi_link`` invents 12
   phantom ``sms_tool`` edges and inflates every ``sms_tool -> ...`` pair. This
   was a real bug in the ad-hoc analysis that produced the 2026-10-04 numbers,
   so it is pinned here rather than trusted.
3. **The self-test harness can go red** -- gutting the resolver must fail.
4. **The ratchet against the real tree** -- it holds at the frozen baseline, the
   summarised facts are pinned, and ``_vendor`` stays out.

The regression this gate exists for: ``docs/architecture.md`` fixes a layer
model, but no gate measured it, so on 2026-10-04 the review graph reported one
strongly connected component spanning all 14 directories with 470 import
statements and nothing could tell a new back-edge from an old one.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import import_layer_ratchet as ilr  # noqa: E402  # type: ignore


@pytest.fixture()
def fixture_tree(tmp_path: Path) -> Path:
    """A throwaway repo root holding the pinned ``sms_tool`` fixture tree."""
    return ilr._build_fixture_tree(tmp_path / "repo")


# --------------------------------------------------------------------------
# The resolver, both directions
# --------------------------------------------------------------------------


def test_absolute_cross_directory_import_becomes_two_edges(fixture_tree: Path):
    counts = ilr.analyze(fixture_tree).pair_counts()
    assert counts["sms_tool -> sms_tool/geo"] == 2


def test_relative_level_two_import_crosses_the_boundary(fixture_tree: Path):
    counts = ilr.analyze(fixture_tree).pair_counts()
    assert counts["sms_tool/accounts -> sms_tool/geo"] == 1
    assert counts["sms_tool/geo -> sms_tool/accounts"] == 1


def test_wildcard_reexport_is_counted(fixture_tree: Path):
    """``from .accounts import *`` in a facade is a real edge, not prose."""
    counts = ilr.analyze(fixture_tree).pair_counts()
    assert counts["sms_tool -> sms_tool/accounts"] == 1


def test_package_relative_self_import_is_not_an_edge(fixture_tree: Path):
    """The 12-phantom-edge regression.

    ``sms_tool/accounts/__init__.py`` does ``from . import helper`` and
    ``from .helper import thing``. Both stay inside ``sms_tool/accounts`` and
    must never be scored as ``sms_tool -> sms_tool/accounts``.
    """
    counts = ilr.analyze(fixture_tree).pair_counts()
    assert counts.get("sms_tool/accounts -> sms_tool/accounts", 0) == 0


def test_same_directory_imports_are_never_edges(fixture_tree: Path):
    counts = ilr.analyze(fixture_tree).pair_counts()
    for source_dir in ("sms_tool", "sms_tool/accounts", "sms_tool/geo"):
        assert counts.get(f"{source_dir} -> {source_dir}", 0) == 0


def test_stdlib_and_prose_are_not_edges(fixture_tree: Path):
    """``import os`` and a comment naming a module must not score."""
    analysis = ilr.analyze(fixture_tree)
    assert not any(e.source_module.endswith("accounts.notes") for e in analysis.edges)


def test_exact_fixture_totals(fixture_tree: Path):
    """The fixture's own totals, NOT the production ones.

    ``scripts/module_move.py``'s ``sync_pinned_totals`` used to rewrite every
    ``"total_module_edges": N`` in this file, which silently replaced this
    fixture pin with the production numbers and left the test comparing a
    seven-module fixture against the real tree.
    """
    analysis = ilr.analyze(fixture_tree)
    assert analysis.totals() == {
        "total_module_edges": 6,
        "ordered_pairs": 5,
        "mutual_pairs": 2,
        "minority_edges": 2,
        "delayed_cross_dir_edges": 1,
        "type_only_edges": 0,
    }


def test_function_local_import_is_delayed_not_module_scope(fixture_tree: Path):
    """A delayed import is the sanctioned cycle-break, so it is reported but
    explicitly outside the frozen metric."""
    analysis = ilr.analyze(fixture_tree)
    module_pairs = {(e.source_module, e.target_dir) for e in analysis.module_edges}
    assert ("sms_tool.gamma", "sms_tool/accounts") not in module_pairs

    delayed = {(e.source_module, e.target_dir) for e in analysis.delayed_edges}
    assert ("sms_tool.gamma", "sms_tool/accounts") in delayed


def test_vendor_tree_is_excluded(fixture_tree: Path):
    analysis = ilr.analyze(fixture_tree)
    assert not any("_vendor" in e.source_module for e in analysis.edges)


def test_minority_direction_picks_the_weaker_way(fixture_tree: Path):
    """``sms_tool -> sms_tool/geo`` (2) is dominant; ``geo -> sms_tool`` is absent,
    so the scored minority edges are only the genuinely mutual pairs."""
    analysis = ilr.analyze(fixture_tree)
    minority = {(e.source_dir, e.target_dir) for e in analysis.minority_edges()}
    assert minority == {
        ("sms_tool/accounts", "sms_tool"),
        ("sms_tool/geo", "sms_tool/accounts"),
    }


# --------------------------------------------------------------------------
# The self-test harness must be able to go red
# --------------------------------------------------------------------------


def test_self_test_passes_on_the_shipped_fixtures():
    assert ilr.resolver_is_trustworthy() is None


def test_self_test_detects_a_resolver_that_finds_nothing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ilr, "analyze", lambda root=None: ilr.Analysis())
    assert ilr.resolver_is_trustworthy() is not None


def test_self_test_detects_a_resolver_that_invents_edges(monkeypatch: pytest.MonkeyPatch):
    """A resolver that scores every pair would pass a naive total-only check."""
    real = ilr.analyze
    monkeypatch.setattr(ilr, "analyze", lambda root=None: real(root) if root else real())
    monkeypatch.setattr(
        ilr,
        "FIXTURE_EXPECTED",
        ilr.FIXTURE_EXPECTED + (("sms_tool", "sms_tool/never", 5),),
    )
    assert ilr.resolver_is_trustworthy() is not None


def test_cli_fails_loudly_when_the_resolver_is_gutted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ilr, "resolver_is_trustworthy", lambda: "gutted")
    assert ilr.main([]) == 1


# --------------------------------------------------------------------------
# The ratchet against the real tree
# --------------------------------------------------------------------------


def test_baseline_is_present_and_well_formed():
    baseline = ilr.load_baseline()
    assert baseline, "import_layer_baseline.json is missing or unreadable"
    # Bind first, narrow the binding: ``isinstance(baseline.get("pairs"), dict)``
    # proves nothing about a *separate* ``baseline["pairs"]`` subscript, so
    # pyright still saw ``object`` at ``.values()``.
    pairs = baseline.get("pairs")
    assert isinstance(pairs, dict)
    assert baseline["total_module_edges"] == sum(pairs.values())


def test_ratchet_holds_for_the_current_tree():
    """The frozen per-pair counts must not have grown."""
    analysis = ilr.analyze(ROOT)
    counts = analysis.pair_counts()
    allowed = ilr._baseline_pairs(ilr.load_baseline())
    grown = [
        f"{pair}: {counts[pair]} > {allowed.get(pair, 0)}"
        for pair in sorted(counts)
        if counts[pair] > allowed.get(pair, 0)
    ]
    assert not grown, "module-level cross-directory edges grew:\n  " + "\n  ".join(grown)


def test_summary_facts_are_pinned():
    """Pin the decomposition so a silent metric change is caught.

    470 raw directory-level edges decompose into 264 module-scope edges (frozen
    here) plus 190 delayed cross-directory imports (frozen by
    ``delayed_import_ratchet.py``).

    276 (was 277) / 54 minority (was 56) on 2026-10-17: the pure auth wire
    helpers (``_is_existing_login_redirect``, ``_with_query_param``,
    ``_invalid_state_auth_response``, ``_auth_request_headers`` and the OTP
    subject constant) moved out of ``auth_flow/steps.py`` into the top-level
    contract module ``sms_tool/transport/auth_wire.py``. ``otp_strategy`` and
    ``phone_registration`` now import them (and ``http_utils``'s
    ``_absolute_url`` / ``_json_or_raw``) directly instead of through the
    ``auth_flow`` package facade, which drops the
    ``sms_tool -> sms_tool/auth_flow`` pair 4 -> 2. The pair
    ``sms_tool/auth_flow -> sms_tool`` grows 10 -> 11 because ``steps`` now
    imports ``auth_wire``; that is the sanctioned remedy for a
    minority-direction edge (move the shared helper into a leaf both sides may
    import), and the totals still fall.

    277 (was 287) / 29 pairs (was 31) / 56 minority (was 60) / 188 delayed (was
    187) on 2026-10-17: ``accounts/account_creation.py`` and
    ``accounts/account_seed.py`` moved to the package root. Both had every
    internal dependency at the top level already (``http_utils``,
    ``auth_headers``, ``codex_sentinel``, ``config``, ``http_client``,
    ``storage``) and ``accounts/`` consumed only two ``account_creation``
    symbols through a delayed import, so the move turned four
    ``sms_tool -> sms_tool/accounts`` edges into same-directory imports. The
    two ordered pairs that disappeared (31 -> 29) are exactly the pairs those
    edges left behind; the delayed count grew by one because
    ``account_recovery`` keeps its function-local import of the moved module.

    187 (was 186) on 2026-10-11: ``codex_oauth._password_login_and_exchange``
    completes a saved TOTP challenge through ``auth_flow.totp`` (the single owner
    of that exchange) via one function-local import. A module-level import grew
    the frozen ``sms_tool -> sms_tool/auth_flow`` pair 4 -> 5, so it stays
    delayed -- the remedy this ratchet's own failure text names.

    186 (was 185) / 287 (was 288) on 2026-10-08: the PayPal browser lane stopped
    importing the protocol lane. ``paypal/orchestrator.py`` held a module-level
    ``from ..paypal_reverse import try_reverse_pay``; it now takes the adapter as
    the injected ``reverse_pay`` parameter (Boundary Rule 21), and the command
    adapter resolves it inside one named helper. A module-level import there
    would have grown the frozen ``sms_tool/commands -> sms_tool`` pair, so the
    helper is function-local -- the remedy this ratchet's own failure text names.
    Net: one module-scope edge left the graph (288 -> 287) and one delayed
    cross-directory edge joined it (185 -> 186). The ``sms_tool/paypal ->
    sms_tool`` pair drops 9 -> 8.

    185 (was 184) on 2026-10-07: ``proxy_edge_probe.edge_challenge_verdict``
    gained one delayed ``from .accounts.account_terminal import
    text_has_account_deactivated``.  ``account_terminal`` is the single owner of
    the deactivation vocabulary (rule 3 of the P0-B S0 judgement: an
    ``account_deactivated`` 403 is not an exit challenge), and a module-level
    import would have grown the ``sms_tool -> sms_tool/accounts`` pair that the
    ratchet freezes -- the same remedy its own failure text names, and the same
    shape ``payment_auth``/``payment_batch`` already use for that package.

    184 (was 183) on 2026-10-06: ``auth_flow/signup.py`` gained one delayed
    ``from ..operator_output import emit`` for the password-page prime's
    operator-facing warnings -- the import-layer ratchet names a function-local
    import as the sanctioned seam for an ``auth_flow -> sms_tool`` edge, and it
    stays delayed because only that one reporting path needs it. Earlier the
    same day, ``pay_link/adapters.py`` added one for the Checkout-create
    Sentinel pair (183 was 182). Two baselines plus this literal all have to
    move together, which is the point of the pin.

    264 (was 267) / 42 minority (was 45) / 190 delayed (was 188) on 2026-10-21:
    provider adapters stopped importing the two application concerns they were
    only *receiving*. ``providers/mailbox_gmail`` and ``providers/mailbox_graph``
    imported ``mailbox_pool_writer.apply_rotation``, and
    ``providers/mailbox_remail`` imported ``desktop_ipc.progress_dots_enabled``;
    both now arrive through ``sms_tool/providers/ports.py``, which imports them
    lazily -- the remedy this ratchet's failure text names for a documented DI
    seam. Three module-scope edges leave (267 -> 264, minority 45 -> 42) and two
    delayed cross-directory edges join (188 -> 190); ``delayed_import_ratchet``
    records 415 -> 417, each with a written reason in
    ``delayed_import_reasons.json``. Pairs and mutual pairs are unchanged: the
    seam stays inside the same ``sms_tool/providers -> sms_tool`` pair.

    190 (was 188) / 267 (was 276) / 28 pairs (was 29) / 10 mutual (was 11) / 45
    minority (was 54) on 2026-10-18: the CLI entrypoint stopped importing every
    command adapter at module scope. Seven adapters plus ``batch_runner``,
    ``storage`` and the helper hooks are now resolved by ``_LazyModule`` proxies
    and per-symbol resolvers, so nine ``sms_tool -> sms_tool/commands`` edges
    leave the graph and that pair disappears (hence 28 pairs, 10 mutual, 45
    minority). Two cross-directory dependencies become function-local seams
    (``commands.email_change`` and ``commands.helpers``), which is the +2 here;
    ``delayed_import_ratchet`` records the wider 414 -> 421 because seven eager
    adapter imports are now local. That is the trade Rule 15 prescribes: a 30 ms
    help screen must not pay for the payment/browser stack, and the import-surface
    test pins the result.
    """
    totals = ilr.analyze(ROOT).totals()
    # 2026-10-23: 437 -> 453. Wiring every caller to its host authority
    # (`sms_tool/transport/endpoints.py`) added 16 module-level edges, all into that one
    # pure-constants leaf module. The alternative -- making each call site a
    # function-local import -- moved 41 statements into
    # `delayed_import_ratchet`, which hides the coupling instead of recording
    # it. This is the reviewed increase: a leaf of string constants is the
    # cheapest edge in the tree, and `endpoints_literal_ratchet` requires it.
    #
    # 2026-10-23 (later): 453 -> 448, pairs 66 -> 65, mutual 18 -> 17. The P1
    # import-cost work turned `registration/__init__.py`, `pay_link/__init__.py`
    # and `payment/link_manager.py` into PEP 562 facades. The shell's
    # `from ..pay_link import *` was the only `payment -> pay_link` runtime
    # edge, so that pair disappears (the mutual pair count drops by one), and
    # the facades no longer import their submodules at module scope. The shell's
    # remaining cross-directory import of `pay_link` is type-only, which is why
    # `type_only_edges` becomes 1 rather than 0.
    #
    # 2026-10-23 (import cleanup + stage proxies): 448 -> 436, minority 47 -> 46.
    # Two changes in one day, both reviewed:
    #   -13: the 37 dead `except ImportError` fallbacks deleted that day included
    #        13 that spelled the shadow copy out as a full `sms_tool.x.y` path.
    #        Those were real module-level edges (unreachable at runtime, but the
    #        graph counts statements), so removing the handler removed them: 12
    #        were majority-direction for their pair and one was the only
    #        minority-direction edge of its pair.
    #   +1:  `paypal_link/__init__.py` now imports `_resolve_stage_proxy` /
    #        `_stage_proxy_is_configured` from their owner `paypal.proxy` instead
    #        of relaying them through `gen_link`. Same pair, same direction, one
    #        more statement -- pairs and mutual pairs are unchanged.
    #
    # 2026-10-24: 436 -> 426, ordered pairs 65 -> 64, delayed 257 -> 256. The
    # dead-code removal took out `accounts/account_payment_eligibility.py` (and
    # its 1011-line test), the `run_phone` compatibility wrapper, the
    # `RegistrationState.CODEX_OAUTH` member and the unused `store.markers`
    # exports. The disappeared ordered pair is the module-level side of that
    # module; the delayed edge was the matching function-local import. Nothing
    # was replaced by a facade, so this is a real reduction, not a relocation.
    #
    # 2026-10-24 (later): 426 -> 431. **Reviewed increase, decomposition only.**
    # `registration/handlers.py` lost its bootstrap and identity stage bodies to
    # `bootstrap_stages.py` / `identity_stages.py`. Those two modules are new
    # source modules, so the edges they declare are new (source, target) pairs
    # even though the *target set* is unchanged: registration -> sms_tool +2
    # (`bootstrap -> operator_output`, `identity -> operator_output`),
    # -> mailbox +1 (`bootstrap -> mailbox.service`), -> providers +1
    # (`bootstrap -> providers.mailbox_graph`), -> proxy +1
    # (`identity -> proxy.entry`; bootstrap's duplicate was offset by deleting
    # handlers' now-unused import). Handler-side imports that existed only for
    # the moved bodies (endpoints, mailbox.service, proxy.entry, auth_headers,
    # fingerprint_pool, checkpoint) were deleted in the same change. No new
    # target module was introduced; splitting one module into three is simply
    # counted three times.
    #
    # 2026-10-24 (auth/register, same reviewed class): 431 -> 432, no pair-count
    # change beyond registration -> sms_tool +1. `auth_stages` and
    # `register_stages` each declare their own `operator_output` edge; deleting
    # handlers' now-unused `_emit` import offsets one of the two, netting +1.
    # The target set is again unchanged — this is the decomposition cost, and it
    # is the last stage body that will move.
    #
    # 2026-10-25: 432 -> 434, **reviewed increase, one shared leaf constant.**
    # The "code defect, not network" exception tuple was copy-pasted in three
    # places (registration/handlers.py, registration/bootstrap_stages.py,
    # payment/batch.py), each with a comment asking the next reader to keep it in
    # sync with the other two. It now lives once, as
    # `INTERNAL_EXCEPTION_TYPES` in kernel/error_classification.py — this
    # ratchet's own failure text names exactly that remedy ("move the shared
    # helper into a leaf module both sides may import"). The two registration
    # stage executors import it at module scope (+2 on registration -> sms_tool);
    # `payment/batch.py` reuses its existing function-local
    # `kernel.error_classification` import, so the payment pair does not move.
    # The alternative — a function-local import in the two executors as well —
    # was rejected for the reason recorded on 2026-10-23 below: it hides the
    # coupling (and puts a `sys.modules` lookup on the exception path) instead of
    # recording a dependency on a leaf of exception types.
    #
    # 2026-10-25 (second): 434 -> 435, same reviewed class as the entry above.
    # `commands/registration.py` converted 18 unguarded `int()/float()` casts on
    # journal/report/argparse values to the canonical tolerant helpers, and those
    # helpers already have exactly one owner: `registration/protocol_helpers.py`
    # (`_safe_int` / `_safe_float`, added there for the stage modules). The module
    # already imports `registration/preflight.py` and `registration/funnel.py` at
    # module scope, so this is +1 on the existing `sms_tool/commands ->
    # sms_tool/registration` pair and no new pair. A function-local import was
    # rejected for the same reason as above; the alternative -- a seventh private
    # copy of a two-line cast -- is the duplication this batched fix removes.
    # 2026-11-01 (P4): 437 -> 433. ``registration/orchestrator.py`` became a
    # hybrid PEP 562 facade: the 45 compatibility re-exports nothing in the module
    # reads are resolved on demand, so their 21 import statements became one
    # ``importlib.import_module`` call plus a literal map. Four module-scope edges
    # left the graph; the 74 names the entry points do read stay eager, which is
    # why this is a reduction rather than a relocation (a pure facade would have
    # moved them into ``TYPE_CHECKING`` and broken the patch seams).
    #
    # 2026-11-01: 435 -> 437, **reviewed increase, one deleted duplicate.**
    # The `registration.*` boolean-flag parse existed twice -- `registration/flags.py`
    # and, verbatim, `auth_flow/steps.py::_registration_flag` -- and both docstrings
    # said the second was a deliberate copy because `auth_flow` could not import
    # the first without growing a minority-direction edge. The parse now lives in
    # `kernel/flags.py`, a leaf that imports nothing from `sms_tool`, so both sides
    # import it: `auth_flow -> sms_tool` 8 -> 9 and `registration -> sms_tool`
    # 91 -> 92. This is the remedy the 2026-10-17 entry above names, paid in two
    # leaf edges for one deleted duplicate -- and unlike a function-local import it
    # records the dependency instead of hiding a `sys.modules` lookup.
    # 2026-11-01 (P6-PR-B, step 1): 433 -> 434. ``kernel/transport.py`` is a new
    # leaf that owns ``TRANSPORT_ERRORS``, and ``registration/preflight.py`` imports
    # it so ``_proxy_scheme_reachable`` can stop swallowing logic errors. This
    # ratchet's own failure text names the remedy (a leaf both sides may import);
    # the alternative -- a second copy of the curl exception tuple in the lane --
    # is the duplication the narrowing exists to remove.
    # 2026-11-01 (P6-PR-B, site 4): +1 auth_flow -> sms_tool. `login.py` imports
    # `kernel/transport.py` for the narrowed prime GET -- the same leaf both the
    # protocol lane and the auth lane may import, so the edge is the remedy, not a leak.
    assert totals == {
        # 2026-10-26 (支付资格 / 代理池管理): 438 -> 435 (-3). The payment
        # qualification feature moved into the payment lane (payment/qualification*)
        # and its cross-directory imports are function-local, so the accounts ->
        # payment and commands -> payment pairs shrank; proxy/admin.py hoists its
        # same-directory imports, leaving only the geo cache lookup deferred.
        #
        # 2026-10-26 (支付资格, earlier the same day): 435 -> 438 (+3, reviewed
        # increase), superseded by the move above.
        # The new batch module imports three shared leaves at module scope --
        # ``config.CFG``, ``batch_circuit_breaker.BatchCircuitBreaker`` and the
        # new ``payment_qualification_states`` vocabulary -- exactly like its
        # sibling ``promotion_batch``. This ratchet's own failure text sanctions
        # importing a shared leaf both sides may use; the alternative (three
        # function-local imports repeated across five helpers) would hide the
        # dependency and put a ``sys.modules`` lookup on every summary row.
        #
        # 2026-11-02 (ratchet modelling correction): 437 -> 473 (+36;
        # ordered_pairs 64 -> 78). ``kernel`` joined ``SUBPACKAGES`` in
        # ``scripts/import_layer_ratchet.py``. Until then every
        # ``..kernel.<leaf>`` import collapsed into the ``sms_tool`` node -- correct
        # for a *subpackage* source (``registration -> sms_tool`` already counted
        # it) but wrong for a *root-module* source, where importer and target both
        # mapped to ``sms_tool`` and the edge was invisible. 35 root -> kernel
        # edges (``config``, ``storage``, ``http_client``, ``desktop_read`` ...
        # importing the leaf layer) existed all along and were simply not counted.
        #
        # This is not new coupling: a root module importing the kernel leaf is the
        # inward direction. It is a one-time visibility correction, so the number
        # may only go down from here like every other pair. The side effect is that
        # pairs previously inflated by kernel imports now read their real value
        # (``registration -> sms_tool`` 91 -> 56, ``accounts -> sms_tool`` 44 -> 36)
        # and 14 new ``X -> sms_tool/kernel`` pairs are frozen.
        #
        # Why it was forced: ``auth_flow``'s P6-PR-B narrowing imported
        # ``kernel.transport.TRANSPORT_ERRORS`` -- the exact leaf this gate's
        # failure text prescribes -- yet the edge landed on ``auth_flow ->
        # sms_tool`` and tripped a cap the leaf never earned. Adding the node is
        # the fix; making that import function-local to dodge the counter would
        # have been the workaround.
        # 2026-11-11 (protocol TLS fingerprint): 486 -> 493 (+7). One new leaf
        # module (``sms_tool/transport/tls_fingerprint.py``) imported by four registration
        # modules and by ``sentinel/client.py``, plus the sentinel self-check
        # imported by ``doctor.py``. Every edge points at a layer-5 leaf.
        #
        # 2026-11-03 (UPI lane state modules): 473 -> 486 (+13). The seven new
        # state modules (identity / ledger / billing / fingerprint / exit health /
        # exit lease / zero eligibility) live in ``sms_tool/payment`` because the
        # file set of ``sms_tool/upi_link`` is frozen
        # (scripts/payment_legacy_manifest.py), and the legacy lane imports them
        # at module scope. This is the inward direction the gate wants -- a legacy
        # lane consuming the shared kernel instead of growing its own copy -- and
        # the alternative (13 function-local imports) would hide the dependency
        # and put a ``sys.modules`` lookup on every identity/billing resolution.
        # 2026-11-19 (protocol transport seam): 493 -> 494 (+1 module-level edge,
        # +7 delayed). ``sms_tool/transport/http_backend.py`` is a new layer-5 root leaf
        # (accepted in docs/architecture.md §Root Module Set) and imports
        # ``kernel.error_classification`` for INTERNAL_EXCEPTION_TYPES instead of
        # re-inlining that tuple. Everything else is function-local on purpose:
        # the selector is consulted once per session, so ``registration`` and
        # ``auth_headers`` reach it through a local import rather than growing the
        # frozen ``registration -> sms_tool`` / root pair counts -- the trade the
        # failure text of this gate prescribes. All seven carry a reasoned entry
        # in ``scripts/delayed_import_reasons.json``.
        # 2026-11-20 (proxy authority): 494 -> 496 edges, 78 -> 80 pairs, 46 -> 48
        # minority. ADR-0011's precondition was met: the three proxy string helpers
        # moved from ``phone_proxy`` to ``proxy/entry.py`` (Rule 13 now covers six
        # helpers, not five) and the payment lane imports the authority directly.
        # ``paypal -> proxy`` gains 2, ``paypal_link -> proxy`` 1,
        # ``upi_link -> proxy`` 2; ``paypal -> sms_tool`` drops 2 and
        # ``paypal_link -> sms_tool`` drops 1. The directory-pair view now names
        # the package that owns the dependency instead of the phone lane it was
        # borrowed through, and ``lane_coupling_ratchet`` shows the payoff:
        # payment -> registration fell from 15 edges to 7.
        # 2026-11-21 (Tier 1 facade retirement): 572 -> 565 edges, 120 -> 119 pairs,
        # 24 -> 23 mutual pairs, 49 -> 48 minority. Retired the seven zero-prod-importer
        # mailbox compatibility facades (sms_tool/mailbox/{cfworker,gmail,graph,icloud_url,
        # remail,smailr}.py and sms_tool/outlook_imap.py), eliminating the last
        # sms_tool -> sms_tool/providers back-edge.
        # 2026-11-21 (Tier 2 retirement): 565 -> 556 edges, 119 -> 118 pairs,
        # 23 -> 21 mutual pairs, 48 -> 44 minority. Retired services/mail-otp-web,
        # K12/workspace online probing (k12_client/k12_identity/workspace_scan),
        # Omakse (omakse_client/commands.omakse/cli_parsers.omakse), and the two
        # root compatibility shims (payment/operation.py, gen_pp_link.py + _PlmProxy).
        # 2026-11-22 (Wave 1 transport/Sentinel alignment + Wave 2 OAICS in-process):
        # 564 -> 580 edges, 152 -> 155 pairs (mutual_pairs=19 and minority_edges=33
        # unchanged; delayed_cross_dir_edges 350 -> 349). Every added edge is strictly
        # inward into Layer 4/5 leaves: account_2fa/account_email_change/codex.oauth
        # now consume transport.{auth_headers,http_backend,tls_fingerprint} and
        # sentinel.client instead of hardcoded UAs/sessions/cached tokens, and the new
        # pay_link/oaics_provider.py brings ideal/pix/kakao/blik/twint/momo in-process
        # over payment.wire.
        # 2026-11-24 (Batch 3A/3B cycle decoupling & native Rust Sentinel FFI):
        # 580 -> 579 edges, 155 -> 153 ordered pairs, 19 -> 18 mutual pairs,
        # 33 -> 32 minority edges, 349 -> 352 delayed cross-dir edges.
        # Broke transport/proxy, paypal/payment, and sentinel/registration cycles
        # (sentinel/client now uses one-way DI registration from
        # registration/sentinel_tokens), migrated phone_proxy callers to
        # proxy.entry, and replaced the Node.js Sentinel runner + upi_link/_vendor
        # with the in-process Rust cdylib FFI (`sentinel/native_ffi.py`).
        # 2026-11-24 (Legacy payment extractor retirement):
        # 579 -> 497 edges, 153 -> 135 ordered pairs, 18 -> 17 mutual pairs,
        # 32 -> 30 minority edges, 352 -> 321 delayed cross-dir edges.
        # Retired sms_tool/{upi_link,paypal_link,wallet}/, pay_link/{adapters,oaics_provider}.py,
        # payment/{regional_payment_adapter,upi_*}.py, and services/protocol-payment/,
        # routing all 15 catalog methods through pay_link/extract_server.py.
        # 2026-11-25 (Team 5-seat trial direct extractor + dead pay_link import cleanup):
        # 497 -> 491 edges (-6) after pruning dead split-era imports from
        # pay_link/{base,normalize,persistence}.py and adding pay_link/team_trial.py.
        # 2026-11-27 (P1 hygiene + shared kernel.native_loader):
        # 491 -> 533 edges (+42), mutual_pairs 17 -> 16 (-1), minority_edges 30 -> 29 (-1).
        # Consolidated 47 duplicated `_load_native_*` helpers into Layer-1 leaf
        # `sms_tool/kernel/native_loader.py` (+44 strictly inward -> kernel edges) and
        # routed `paypal/extract.py`'s `CHATGPT_TIMEOUT` directly to `kernel.timeouts`
        # (+1 inward edge), while clearing all 92 F401 unused imports removed 3 stale
        # cross-dir edges including one mutual directory pair (`payment <-> paypal`).
        # 2026-11-27 (P2.1–P2.3 layering, root trim 11->7, monolith splits):
        # 533 -> 528 edges (-5), ordered_pairs 135 -> 133 (-2), mutual_pairs 16 -> 14 (-2),
        # minority_edges 29 -> 26 (-3), delayed_cross_dir_edges 321 -> 318 (-3).
        # Relocated batch_circuit_breaker/cross_process_gate/humanize into kernel/,
        # account_seed into store/, config_usage into config/; converted paypal/__init__.py
        # to a PEP 562 lazy facade (layer_manifest allow 3 -> 0); split the top 8 >1000L
        # Python monoliths into sibling modules with zero cross-dir edge inflation.
        # 2026-11-27 (Wave-11 Rust PyO3 migrations):
        # 528 -> 531 edges (+3 strictly inward -> kernel.native_loader edges for
        # pay_link/extract_server.py, paypal/reverse_protocol.py, accounts/wham_usage.py;
        # ordered_pairs=133, mutual_pairs=14, minority_edges=26 unchanged).
        # 2026-11-28 (Driver vocabulary kernel downshift, stage-proxy health extraction,
        # operator_output migration & Wave-15/16 Rust PyO3 migrations):
        # 531 -> 538 edges (+4 Wave-16 strictly inward -> kernel.native_loader edges,
        # +2 strictly inward -> observability.operator_output edges in accounts/account_scan
        # & commands/payment, +1 registration_drivers/base -> kernel/driver_env and
        # +1 paypal/proxy -> proxy/stage_health, offset by removing registration/orchestrator
        # -> registration_drivers/base), ordered_pairs=133, mutual_pairs 14 -> 13 (-1,
        # eliminating registration <-> registration_drivers), minority_edges 26 -> 25 (-1).
        # 2026-11-28 (Protocol card payment hardening & Wave-17 Rust PyO3 ports):
        # 538 -> 539 edges (+1 strictly inward Layer 4 -> Layer 5 leaf edge
        # `payment/protocol_pay -> operation_journal` for durable idempotency &
        # replay protection on card confirmation; Wave-17's four crates reused
        # existing same-dir/existing `load_native_module` imports for 0 net edges;
        # ordered_pairs=133, mutual_pairs=13, minority_edges=25 unchanged).
        # 2026-12-02: 539 -> 538 (-1) after merging two `from ..proxy.entry`
        # statements in `accounts/account_identity.py` into one.
        # 2026-12-02 (promotion_states kernel downshift): 538 -> 539 (+1 strictly
        # inward Layer 5 compatibility re-export `payment/promotion_states ->
        # kernel/promotion_states`), ordered_pairs 133 -> 130 (-3: accounts->payment,
        # desktop->payment, store->payment all removed), mutual_pairs 13 -> 12 (-1,
        # breaking `payment <-> store`), minority_edges 25 -> 24 (-1).
        # 2026-12-02 (Batch 2A/2B layering decoupling): 539 -> 549 (+10 strictly
        # inward Layer-5 leaf edges into kernel/proxy/observability), ordered_pairs
        # 130 -> 128 (-2), mutual_pairs 12 -> 10 (-2, breaking desktop <-> mailbox
        # and desktop <-> phone), minority_edges 24 -> 22 (-2), delayed_cross_dir_edges
        # 310 -> 303 (-7). Cut geo->phone, mailbox/phone/providers->desktop,
        # config/store->payment (via kernel.payment_contract), proxy->accounts (via
        # kernel.account_terminal & proxy.routing affinity), proxy->mailbox/payment,
        # and unified redact_proxy_url/normalize_proxy_url callers onto proxy.entry.
        # 2026-12-02 (Wave-19 Rust PyO3 migrations): 549 -> 551 (+2 strictly inward
        # -> kernel.native_loader edges for proxy/health.py and
        # providers/outlook_imap_client.py; ordered_pairs=128, mutual_pairs=10,
        # minority_edges=22, delayed_cross_dir_edges=303 unchanged).
        # 2026-12-02 (Retire payment/{method_config,promotion_states} compat shells):
        # 551 -> 552 (+1 strictly inward Layer 4 -> Layer 5 leaf edge
        # `paypal/proxy -> kernel.payment_contract`, eliminating delayed
        # `paypal/proxy -> payment.method_config`; delayed_cross_dir_edges 303 -> 302).
        # 2026-12-19 (Wave-24 Rust PyO3 migrations): 579 -> 581 edges (+2 strictly
        # inward -> kernel.native_loader edges for proxy/routing.py and
        # browser/fingerprint_pool.py; ordered_pairs=126, mutual_pairs=7,
        # minority_edges=19, delayed_cross_dir_edges=303 unchanged).
        # 2026-12-02 (Transitive load_native_module cleanup, 3 mutual-pair breaks,
        # and CURRENCY_MAP single-source unification):
        # 552 -> 579 (+27 net: +31 strictly inward -> kernel leaf edges replacing
        # 27 transitive/attribute load_native_module piggybacks and 4 kernel downshifts,
        # offset by -4 removed lateral/back edges: `sms_tool -> payment`, `desktop ->
        # registration`, `transport -> proxy`, and `sentinel -> transport`);
        # ordered_pairs 128 -> 126 (-2), mutual_pairs 10 -> 7 (-3, breaking
        # `sms_tool <-> payment`, `proxy <-> transport`, `desktop <-> registration`),
        # minority_edges 22 -> 19 (-3), delayed_cross_dir_edges=302 unchanged.
        # 2026-12-20 (deep-scan T1 cleanup): 581 -> 580 (-1). Retiring the
        # 0.5x `browser-fingerprint-validate-rs` unit dropped the only
        # `kernel.native_loader` import in `browser/fingerprint_pool.py`, so the
        # `browser -> kernel` pair goes 3 -> 2 (strictly downward, no new edge).
        # 2026-12-20 (deep-scan T2 / D2 `paypal/extract.py` split): 580 -> 599
        # (+19, reviewed increase; ordered_pairs 126, mutual_pairs 7,
        # minority_edges 19 unchanged). Splitting the 1,119-line class into
        # `paypal/extract_{proxy,checkout,stripe,approve}.py` duplicates its
        # inward imports per stage module (`paypal -> payment` 6 -> 20,
        # `paypal -> transport` 4 -> 7, `paypal -> kernel` 9 -> 10,
        # `paypal -> proxy` 3 -> 4); every added edge points inward at a Layer-5
        # leaf. The alternative -- routing all four stage modules through one
        # shared imports module -- would only move the same edges behind an
        # extra module.
        # 2026-12-20 (deep-scan T3 / D3+D7 splits): 599 -> 620 (+21, reviewed
        # increase; ordered_pairs 126, mutual_pairs 7, minority_edges 19,
        # delayed_cross_dir_edges 316 unchanged). Splitting
        # `commands/registration.py` into `registration_{contract,promotion,persist,at200}.py`
        # and `mailbox/router.py` into `mailbox/{config,polling}.py` repeats the
        # parent module's inward imports per stage module:
        # `commands -> sms_tool` 2 -> 3, `commands -> kernel` 2 -> 4,
        # `commands -> registration` 4 -> 11, `mailbox -> sms_tool` 3 -> 6,
        # `mailbox -> providers` 10 -> 18. Every added edge points inward at a
        # Layer-4/5 leaf (config, kernel, providers, registration), and the
        # alternative -- routing all moved functions through one shared imports
        # module -- only hides the same edges behind an extra module.
        # 2026-12-20 (deep-scan T4 / D8 mailbox vocabulary leaf): 620 -> 624
        # (+4, reviewed increase; ordered_pairs 126 -> 129, mutual_pairs
        # 7 -> 6, minority_edges 19 -> 11, delayed_cross_dir_edges 316 -> 317).
        # The provider-independent vocabulary (`mailbox_vocab/{types,errors,
        # quarantine,mail_otp}.py`) moved out of `sms_tool/mailbox/`, so the
        # 8 `providers -> mailbox` edges became `providers -> mailbox_vocab`
        # and the `mailbox <-> providers` mutual pair is gone. Four shims in
        # `sms_tool/mailbox/` re-export the old paths (4 new `mailbox ->
        # mailbox_vocab` edges), and `mailbox_vocab` imports two Layer-5 leaves
        # (`config`, `kernel`) plus one root (`sms_tool` via `quarantine`).
        # 2026-12-20 (A2 retirement): 628 -> 627 (-1). Retiring the below-1.1x
        # `wham-usage-rs` unit removed its only `kernel.native_loader` import in
        # `accounts/wham_usage.py`, so `accounts -> kernel` drops by one.
        # The net +4 is the shim re-export cost of keeping historical import
        # paths alive, paid once instead of rewriting ~41 test call sites.
        # 2026-12-20 (deep-scan T4 / D10 materialized derived columns):
        # 624 -> 628 (+4, reviewed increase; ordered_pairs 129, mutual_pairs 6,
        # minority_edges 11, delayed 317 unchanged). The single derivation
        # owner `kernel/session_derived.py` is imported at module scope by
        # `desktop/read.py` (+1 `desktop -> kernel`) and by the write path
        # `store/{connection,accounts,markers}.py` (+3 `store -> kernel`).
        # Every added edge points inward at Layer 5; the alternative (keeping
        # the derivation duplicated in desktop and store) is the drift risk
        # the materialization exists to remove.
        # 2026-12-23 (upi_link re-registration + in-process Sentinel):
        # 627 -> 673 edges (+46, reviewed increase), ordered_pairs 129 -> 136,
        # mutual_pairs=6 and minority_edges=11 unchanged, delayed_cross_dir_edges
        # 322 -> 329. Re-registered `sms_tool/upi_link` as a layer-4 subpackage
        # after the 2026-11-24 retirement. The seven new pairs are inward or
        # same-layer: `upi_link -> geo` 1, `kernel` 3, `payment` 27, `paypal` 1,
        # `proxy` 5, `sentinel` 1, `transport` 8. Sentinel minting now uses
        # `sms_tool.sentinel`; `upi_link/_vendor` is gone. Five new deferred
        # delayed imports carry reasons in `delayed_import_reasons.json`.
        # 2026-12-23 (cross-process lock + cookie/env leaf convergence):
        # 673 -> 679 edges (+6, reviewed increase), ordered_pairs 136 -> 137,
        # mutual_pairs=6 and minority_edges=11 unchanged, delayed_cross_dir_edges
        # 329 -> 331. Two new Layer-1 leaves with one owner each
        # (`kernel/env_values.py` for env coercion, `kernel/cookie_header.py`
        # for Cookie header parsing) replace three duplicated pure-Python
        # copies: `payment -> kernel` +2, `session -> kernel` +2,
        # `upi_link -> kernel` +1 (`upi_link/env.py` delegates), and
        # `upi_link/env.py::_emit` now writes through
        # `observability.operator_output.safe_print` (+1 `upi_link ->
        # observability`) instead of a bare `print`. Every edge points inward at
        # a layer-5 leaf / the operator-output seam; the alternative is keeping
        # the copies that had already drifted (the UPI one only knew the
        # `__Secure-` cookie prefix).
        # 2026-12-23 (UPI stages split into gate_stages / tax_stages / redirect_stage):
        # 679 -> 682 edges (+3), ordered_pairs 137 unchanged (no new pair types),
        # mutual_pairs=6, minority_edges=11. The three stage slices are new sibling
        # modules inside `upi_link/` importing `payment.pp_link_helpers` and
        # `transport.endpoints` directly (tax +2 payment edges, redirect +1 transport).
        # 2026-12-25 (registration Batch 5 convergence): 687 -> 681 edges (-6),
        # ordered_pairs 137 -> 135 (-2), mutual_pairs 6 -> 4 (-2), minority_edges
        # 11 -> 7 (-4). `auth_flow -> registration` lost all 3 edges (shared
        # validate_email_otp moved to transport.http_utils; rate-limit cooldown
        # state moved to transport.backoff; `_safe_int` local copy pinned by a
        # parity test) and `browser -> registration_drivers` lost both `pool.py`
        # imports (function-local provider-classified imports instead); the
        # former also dropped an unused `account_creation -> codex.sentinel`
        # module import. Both directory mutual pairs disappeared.
        # 2026-12-31 (state-file convergence): 681 -> 685 edges (+4),
        # ordered_pairs=135, mutual_pairs=4, minority_edges=7 unchanged,
        # delayed_cross_dir_edges 350 -> 349 (-1). `proxy/state_file.py` moved
        # to `kernel/state_file.py` (one owner for the temp-file + os.replace
        # idiom, plus `atomic_write_bytes` / `update_state_file`) and the six
        # hand-rolled copies (billing cursor, UPI identity ledger, UPI exit
        # lease, config-usage cache, phone pool state, mailbox pool write-back,
        # imported-session files) now import it. The four added module edges are
        # the callers that had no kernel import to extend (`config.usage`,
        # `accounts.account_import`, `mailbox.pool_writer`,
        # `payment.upi_exit_lease`); `phone.pool`, `payment.pp_link_helpers` and
        # `payment.upi_identity_store` reused an existing kernel import, and
        # `proxy.health` / `proxy.stage_health` dropped an unused or now-covered
        # `cross_process_gate` import, so the proxy pair stayed at 11. The two
        # delayed edges the 2026-12-30 merge had added (`phone_proxy ->
        # proxy.state_file`, `proxy.state_file -> kernel.cross_process_gate`)
        # collapsed into one, which is the -1.
        # 2026-12-31 (browser_flow split, P4): 685 -> 693 edges (+8),
        # ordered_pairs=135, mutual_pairs=4, minority_edges=7 and
        # delayed_cross_dir_edges=352 unchanged. `browser_flow/orchestrator.py`
        # (2145 lines) split into `post_totp_session.py` (relogin + token
        # refresh) and `result_assembly.py` (finalize + error mapping), with
        # two-line forwarders left in orchestrator so every
        # `patch.object(orchestrator, ...)` target still intercepts. The eight
        # added statements are the moved bodies' own leaf imports
        # (`registration_drivers -> registration` +7: chatgpt_bootstrap,
        # outcome, progress, result, state; `-> mailbox` +1: router) which the
        # single module used to declare once and three modules now need.
        # 2026-12-31 (payment egress state census, P5): 693 -> 694 (+1).
        # `payment/egress_state.py` aggregates the payment lane's four egress
        # state stores for `scripts/proxy_census.py` and
        # `scripts/proxy_health_prune.py`; it imports `proxy.stage_health` at
        # module scope (`payment -> proxy` 2 -> 3) instead of re-reading the
        # stage-health JSON shape.
        # 2026-12-31 (protocol-payment alignment, 9 items): 694 -> 696 (+2).
        # `payment/canary.py` imports `transport.endpoints` at module scope
        # (`payment -> transport` 6 -> 7) and `store/checkpoints.py` imports
        # `kernel.secret_envelope` (`store -> kernel` 8 -> 9). The five new
        # payment modules (canary, card_source, checkout_variants, pricing_config,
        # upgrade) are declared layer 4 in scripts/layer_manifest.json, which is
        # what keeps their imports of the layer-4 payment siblings inward.
        # 2027-01-02 (scalar-coercion consolidation): 696 -> 715 (+19).
        # ``_as_int``/``_int``/``_as_float``/``_text`` were copied into 19
        # modules across payment / proxy / sentinel / registration / accounts.
        # They now alias the single owner ``sms_tool.kernel.coercion`` (layer 5,
        # which every lane may import); each file pays one inward import
        # statement in exchange for deleting a private copy of the exception
        # tuple. Delayed edges 363 -> 369 are the four reasoned lazy imports
        # added for the same pass (429 per-exit circuit, payment reconciliation,
        # cross-ledger egress reputation, pinned protocol backend).
        "total_module_edges": 714,
        "ordered_pairs": 135,
        "mutual_pairs": 4,
        "minority_edges": 7,
        # 2026-10-21: 188 -> 190 when the provider ports seam (providers/ports.py)
        # took over the mailbox_pool_writer and desktop_ipc imports as delayed
        # ones. Before that, 190 -> 188 when store/connection.py stopped
        # importing the sms_tool.storage shell inside _init_cache_key/_connect.
        # 2026-10-23 (P1): 256 -> 257 for the deferred
        # `payment/routing.py -> proxy.routing` import that cut ~300 ms from
        # every `payment.routing` consumer (see its reason in
        # `delayed_import_reasons.json`).
        # 2026-10-26: 257 -> 260 (+4) for the failed-run mailbox ledger
        # (`mailbox/reclaim.py`, `registration/result.py`). Three edges are the
        # ledger's own dependencies — `cross_process_gate`, `kernel.paths`,
        # `kernel.error_classification` — imported inside the functions because a
        # module-level `mailbox -> root` import would raise the frozen
        # `mailbox -> sms_tool` pair above its cap, which is exactly the trade
        # `import_layer_ratchet`'s failure text prescribes. The fourth
        # (`registration/result.py -> mailbox/reclaim.py`) is failure-only, so it
        # has no business running on every successful registration. All four
        # carry a reasoned entry in `delayed_import_reasons.json`.
        #
        # 2026-10-26 (proxy intelligence P0/P1): 260 -> 266 (+6 statements,
        # +4 edges). `proxy/screening.py -> geo.resolver` (2 statements: the two
        # probe helpers), `proxy/asn_registry.py -> geo` (1) and
        # `proxy/asn_registry.py -> kernel.paths` (1) are function-local because
        # the frozen `proxy -> geo` pair was empty and `proxy -> sms_tool` sat at
        # its cap; the remaining 2 statements are `batch_runner ->
        # proxy.asn_registry` imported at its two call sites to keep
        # `sms_tool -> sms_tool/proxy` at 2. Same trade this ratchet prescribes,
        # same reasoned entries.
        #
        # 2026-10-27 (支付资格 egress hardening): 294 -> 297 (+3). Reviewed
        # increase: `batch_runner -> proxy.dynamic`, `payment/qualification_batch
        # -> endpoints` (Stripe preflight host resolved at call time) and
        # `payment/qualification -> payment.wire` (country -> currency map) are
        # function-local, each with a reasoned entry in
        # `delayed_import_reasons.json`.
        #
        # 2026-10-28 (account identity provenance): 297 -> 298 (+1).
        # `desktop_read -> accounts.account_identity` is function-local inside
        # `_identity_payload`: the desktop read is the hot start path and
        # `account_identity` pulls the fingerprint pool plus `phone_proxy`
        # (requests). The reader is used so the `fingerprint_key`/`proxy_affinity`
        # field names keep one owner instead of a second copy in the payload
        # builder. Reasoned entry added to `delayed_import_reasons.json`.
        #
        # 2026-10-31 (HAR 2026-10-28: `email_otp_validate` flow): 298 -> 300
        # (+2). `registration/otp_stages.py -> sms_tool.sentinel` resolves the
        # flow name for the `otp_validate_email_otp_validate_flow` A/B arm, and
        # `sentinel_tokens -> sms_tool.sentinel` names it inside the legacy
        # issuer. Both are `provider`-classified (self-evident: the Sentinel
        # package is imported on the path that needs it). A module-level import
        # would have raised the frozen `registration -> sentinel` module pair AND
        # pulled the Node runner (`subprocess`, `tempfile`) into every
        # `sms_tool` startup, which is the trade this ratchet prescribes.
        # 2026-11-02: 300 -> 307 (+7). Two are this session's reviewed seams: the
        # `providers/ports.py -> http_client` deferred edge that removed the last
        # module-scope `providers -> sms_tool` request import (``sms_vendor_api``
        # was the only provider reaching for the retry transport directly), and the
        # delayed imports that replaced redundant function-local `os` / `CFG` /
        # `sms_providers` lookups in `desktop_read`. The rest came with the
        # in-flight desktop/registration refactor; every one carries an entry in
        # `delayed_import_reasons.json` where its reason is not rule-derived.
        # 2026-11-11: 310 -> 311. ``sentinel/selfcheck.py`` is imported inside
        # ``doctor._probe_sentinel_runtime`` so the vendor integrity check cannot
        # run at import time.
        #
        # 2026-11-03: 307 -> 310. Three reviewed seams came with the same work:
        # ``payment/routing.py`` and ``payment/batch.py`` resolve the exit lease
        # inside the function that needs it (so the payment kernel does not import
        # the UPI state modules on the hot path), and
        # ``payment/upi_identity_store.py`` defers ``kernel.paths`` /
        # ``cross_process_gate`` so a module every identity lookup imports stays
        # free of them at import time. All three carry an entry in
        # ``delayed_import_reasons.json``.
        # 2026-11-19 (CPA 导出导入器): 318 -> 326 (+8). The new
        # ``accounts/account_import.py`` reaches ``session_builder``,
        # ``session_converter``, ``store.accounts``, ``storage`` and
        # ``kernel.paths`` from inside its functions, and the CLI seam
        # (``commands/accounts.py``) imports the importer plus ``diagnostics``
        # lazily. All of it is deliberate: the module-level counts
        # (``accounts -> sms_tool`` etc.) stay at their frozen values, which is
        # exactly the trade this gate's failure text prescribes for a leaf
        # reached only by ``--import-account-json``. Each edge carries a reason
        # in ``scripts/delayed_import_reasons.json``.
        #
        # 2026-11-19: 311 -> 318 (+7) for the protocol transport seam
        # (``http_backend``) plus the Sentinel SDK refresh: the selector is
        # imported locally by ``registration/preflight.py``,
        # ``registration/protocol_helpers.py`` and ``transport/auth_headers.py``; the
        # refresh path imports ``endpoints``, ``auth_headers``, ``kernel.paths``
        # and the transport itself. Each is reasoned in
        # ``scripts/delayed_import_reasons.json``.
        #
        # 2026-11-20: 326 -> 327 (+1). The page-context checkout fallback
        # (``capability_browser``) used to have zero production readers; it is
        # now wired from ``pay_link/core.py`` behind
        # ``PP_CAPABILITY_BROWSER_FALLBACK``, imported inside the switch branch so a
        # default probe never loads the browser stack. Reason recorded in
        # ``scripts/delayed_import_reasons.json``.
        #
        # 2026-11-20 (proxy authority): 327 -> 329 (+2). The three proxy string
        # helpers moved from ``phone_proxy`` to ``proxy/entry.py`` (ADR-0011's
        # precondition), so ``payment/qualification.py`` now names
        # ``proxy.entry`` in its two function-local imports and the payment lane
        # imports the authority directly instead of borrowing the phone lane's
        # name. Same reason entry as above; the module-level counts are unchanged
        # because those two imports stay function-local on purpose.
        # 2026-11-21 (Tier 2 retirement): 362 -> 356 (-6). Removing omakse_client,
        # k12_identity, and moving payment/capability.py from deferred gen_pp_link
        # imports to intra-package `from . import wire` trimmed delayed cross-dir edges.
        # 2026-11-22: 350 -> 349 (-1) after hoisting transport.auth_headers imports
        # in accounts/account_2fa.py and proxy.entry/base64 in proxy/bridge.py.
        # 2026-11-24 (Batch 3A/3B): 349 -> 352 (+3) for sanctioned lazy
        # cycle-break / DI edges (all recorded in delayed_import_reasons.json).
        # 2026-11-24 (Legacy payment extractor retirement): 352 -> 321 (-31)
        # after removing legacy UPI/PayPal-link/wallet packages and regional adapters.
        # 2026-11-27 (P2.1–P2.3): 321 -> 319 (-2) after root-module relocations and
        # monolith splits eliminated redundant cross-dir delayed imports.
        # 2026-11-27 (Protocol card payment migration): 319 -> 316 (-3) after
        # consolidating repeated link_manager & desktop.ipc delayed imports in
        # commands/payment.py into shared helpers while adding zero module edges.
        # 2026-11-28: 316 -> 310 (-6) after hoisting config/schema.py's three delayed
        # registration_drivers imports to module-scope kernel.driver_env, moving
        # proxy_key's strip_session_id call into same-package proxy/stage_health.py,
        # and replacing commands/payment.py's function-local safe_print imports with
        # module-scope observability.operator_output.emit.
        # 2026-12-02 (Batch 2A/2B layering decoupling): 310 -> 303 (-7) after
        # hoisting config/schema.py's payment imports and store/normalize.py's
        # normalize_payment_method to kernel.payment_contract, proxy/edge_probe.py's
        # deactivation check to kernel.account_terminal, geo/resolver.py to
        # proxy.entry, and removing proxy/routing->accounts and
        # proxy/registry->{mailbox,payment} delayed inversions.
        # 2026-12-02 (Retire payment/method_config shell): 303 -> 302 (-1) after
        # hoisting paypal/proxy.py's method_payment_config import to module-scope
        # kernel.payment_contract.
        # 2026-12-03 (credential rotation): 302 -> 305 (+3, reviewed increase).
        # `cfworker_admin_token`, `cpa_mode.api_token` and `sub2api.password` were
        # one reused string, so rotating one meant three services had to be ready
        # at once. Each slot now resolves through `kernel.env_loader.secret_or_env`
        # from its own variable. The imports are function-local on purpose: a
        # module-scope `..kernel` import would grow the frozen
        # `importers -> sms_tool/kernel` and `providers -> sms_tool/kernel` pairs,
        # which is the remedy this ratchet's own failure text names.
        # 2026-12-07 (phone_proxy HTTPS trace probe): 305 -> 306 (+1, reviewed
        # increase). `phone/phone_proxy._probe_proxy_live` replaces cleartext
        # `http://ip-api.com/json` with `geo.resolver.probe_exit_geo` against
        # `https://cloudflare.com/cdn-cgi/trace`; keeping the import function-local
        # keeps the frozen `sms_tool/phone -> sms_tool/geo` module pair at 0, with
        # reason recorded in `scripts/delayed_import_reasons.json`.
        # 2026-12-07 (payment/wire TLS extension permutation): 306 -> 307 (+1,
        # reviewed increase). `payment/wire._apply_checkout_tls_fingerprint`
        # applies per-account TLS extension permutation via `transport.tls_fingerprint`
        # without growing the frozen `sms_tool/payment -> sms_tool/transport`
        # module-scope pair.
        # 2026-12-08 (retire P1-18 otp_validate_email_otp_validate_flow): 307 -> 306
        # (-1) after removing `registration/otp_stages -> sentinel` delayed import.
        # 2026-12-20 (P1-3 cycle break): 315 -> 316 (+1, reviewed increase).
        # `transport.auth_headers <-> transport.tls_fingerprint` was a module-level
        # cycle (dependency_graph: 1 -> 0). The session wrapper moved to its owner
        # `tls_fingerprint.apply_to_session`, and `accounts/account_promotion.py`
        # imports it inside `_promotion_http_session` so the frozen
        # `accounts -> transport` module-level pair stays at 14; reason recorded in
        # `scripts/delayed_import_reasons.json`.
        # 2026-12-20 (deep-scan T4 / D8): 316 -> 317 (+1). `mailbox_vocab/
        # quarantine.py` keeps the lazy `providers.mailbox_graph`/`mailbox_remail`
        # imports (`provider` class, no reason needed) and `mailbox_vocab/
        # mail_otp.py` imports `kernel.native_loader` at module scope; the one
        # deferred edge is the `mailbox/mail_otp.py` shim lazily resolving
        # `_`-prefixed names so it is not a private consumer of the watched hub.
        # 2026-12-22 (desktop cooperative cancel): 317 -> 322 (+5, reviewed
        # increase). `cli.py` starts the stdin cancel listener for `--desktop-ipc`
        # children and wraps one registration CLI run (preflight + purchase +
        # every batch round) in `cancel_scope`; `commands/registration.py`
        # aborts its probe loop on cancel, and `commands/registration_at200.py`
        # stops the replenishment loop before buying more mailboxes. All edges
        # are function-local (`startup` class) and baseline/reason entries are
        # updated.
        # 2026-12-23 (upi_link re-registration): 322 -> 329 (+7). The re-added
        # package keeps seven function-local cross-directory imports: three
        # `payment/upi_* -> kernel` path/lock helpers, `upi_link/config.py`
        # reaching `sms_tool.config` and `proxy.entry`, plus the provider-class
        # `session -> sentinel` and `stripe -> browser.captcha_solver` seams.
        # The five deferred edges carry reasons in
        # `scripts/delayed_import_reasons.json`.
        # 2026-12-23 (cross-process lock + cookie/env leaf convergence):
        # 329 -> 331 (+2). `payment/upi_exit_lease.py` now takes its mutex from
        # `kernel.cross_process_gate.cross_process_write_lock` (function-local,
        # one lock owner) and `payment/routing.py` resolves the opt-in lease
        # module at proxy-selection time; both carry reasons in
        # `scripts/delayed_import_reasons.json`.
        # 2026-12-23 (live UPI run follow-up): 331 -> 332 (+1).
        # `commands/payment_links._upi_stored_auth_context` resolves the stored
        # account row (device id + cookie header) for `--generate-upi-qr` inside
        # the function, so the CLI import path stays free of the store (the
        # pre-retirement CLI only accepted `--device-id`/`--session-token`).
        # 2026-12-24: 332 -> 333 (+1). Post-2FA OAuth token refresh in browser
        # finalize function-locally reuses accounts.account_recovery
        # (relogin_chatgpt_email_account) so the frozen module-level pair is
        # unchanged; reason recorded in delayed_import_reasons.json.
        # 2026-12-25: 334 -> 340 (+6 distinct cross-dir delayed pairs, module
        # edges 334 -> 340 in import-layer view). Pool factory/error types lazy
        # loaded (provider-classified, 2 new edges), `http_utils -> codex.sentinel`
        # lazy loaded (reasoned entry), plus function-local rate-limit/cooldown
        # delegates in `concurrency.py` (same existing edge pair).
        # 2026-12-29: 344 -> 347 (+3). Liveness import deadlock fix: the calling
        # thread preloads what workers used to lazy-load concurrently --
        # `recovery_batch -> registration_drivers` (+2: browser_flow and
        # external_sessions), `account_recovery -> paypal` (+1: preload helper
        # for paypal.proxy). Both are function-local and reasoned in
        # delayed_import_reasons.json; the module-level graph is unchanged
        # (lane_coupling still reports 6 outside payment importers). The 344th
        # edge was the lazy `accounts.password_set` for opt-in
        # password_step_otp_fallback.
        # 2026-12-30: 347 -> 348 (+1). `account_recovery._relogin_otp_timeout`
        # imports `mailbox.polling.default_otp_timeout_for_provider` inside the
        # function so the relogin OTP poll is capped by the provider default
        # instead of the 300 s relogin budget; a module-scope import would have
        # raised the frozen `accounts -> mailbox` pair count instead.
        # 2026-12-30 (later): 348 -> 350 (+2). Proxy-state merge: the phone probe
        # cache writes through `proxy.state_file` (delayed: `phone -> proxy` is
        # not a module-level pair) and that helper takes the cross-process lock
        # lazily (delayed: `proxy -> kernel` was at its frozen 11).
        # 2026-12-31 (batch probe convergence, P3): 349 -> 352 (+3) delayed,
        # module-level counts unchanged. `store.account_payloads` is the one
        # owner of the "load N accounts for a batch probe" loop (both
        # promotion_batch and qualification_batch re-implemented it, and both
        # had to remember the raw_json merge), and `cli_dispatch.
        # drop_pool_member_explicit` is the one owner of "a --proxy the
        # --proxy-pool already carries is not a pin". All three imports are
        # function-local against targets those files already imported late
        # (`..storage`, `..proxy.routing`), so no module-level pair grew.
        # 2026-12-31 (protocol card payment CAPTCHA solving): 362 -> 363 (+1)
        # delayed, module-level counts unchanged. `payment/protocol_pay_common.
        # solve_passive_captcha` imports `browser.captcha_solver` inside the
        # function (reason: ``provider``): the payment layer (layer 5) must not
        # import the layer-4 browser adapter at module scope, and Playwright
        # must not load on every payment import.
        "delayed_cross_dir_edges": 370,
        # Imports under `if TYPE_CHECKING:` never run, so they are not runtime
        # edges. 1 here since 2026-10-23: `payment/link_manager.py` declares its
        # `pay_link` re-exports type-only (the module is not a package, so the
        # lazy `__getattr__` resolves them at runtime instead).
        #
        # 2 since 2026-10-26: `proxy/screening.py` names `ProxyGeo` for
        # annotations only — the screening module duck-types the geo object and
        # deliberately never imports the geo stack at module scope (see the note
        # at the top of that module).
        # 2026-11-01 (P4): 3 -> 15. ``registration/orchestrator.py`` now declares
        # its 45 lazy re-exports to pyright in 16 grouped ``TYPE_CHECKING`` imports.
        # Declaring them is what keeps those names typed for consumers; the cost is
        # recorded here rather than hidden by dropping the declaration.
        "type_only_edges": 13,
    }


def test_a_type_checking_import_is_not_a_runtime_edge(tmp_path: Path):
    """The registration stage cluster looked like a 9-module cycle until these
    were classified: every stage names the workflow for annotations only."""

    nl = chr(10)
    for rel, text in {
        "__init__.py": "",
        "handlers.py": "from .stages import run" + nl,
        "stages.py": (
            "from typing import TYPE_CHECKING"
            + nl
            + "if TYPE_CHECKING:"
            + nl
            + "    from .handlers import Workflow"
            + nl
        ),
    }.items():
        path = tmp_path / "sms_tool" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline=nl)

    analysis = ilr.analyze(tmp_path)
    assert [(e.source_module, e.target_module) for e in analysis.all_module_edges()] == [
        ("sms_tool.handlers", "sms_tool.stages")
    ]
    # The annotation-only edge must not appear in any runtime bucket: only the
    # real handlers -> stages edge is a same-directory runtime edge.
    assert analysis.type_edges == []
    assert [(e.source_module, e.target_module) for e in analysis.same_directory] == [
        ("sms_tool.handlers", "sms_tool.stages")
    ]


def test_vendor_tree_stays_out_of_the_real_scan():
    analysis = ilr.analyze(ROOT)
    assert not any("_vendor" in e.source_module for e in analysis.edges), (
        "vendored code is not ours to re-layer and must stay out of the ratchet"
    )


def test_updating_the_baseline_cannot_silently_raise_a_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``--update-baseline`` is the reviewed lowering path; it must write what it
    measured, so a later run against that file passes."""
    target = tmp_path / "baseline.json"
    monkeypatch.setattr(ilr, "BASELINE", target)
    assert ilr.main(["--update-baseline", "--root", str(ROOT)]) == 0
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["pairs"] == ilr.analyze(ROOT).pair_counts()
    monkeypatch.setattr(ilr, "load_baseline", lambda *a, **k: written)
    counts = ilr.analyze(ROOT).pair_counts()
    assert not [p for p in counts if counts[p] > written["pairs"].get(p, 0)]


# --------------------------------------------------------------------------
# Layer direction: the reviewed module map in scripts/layer_manifest.json.
# --------------------------------------------------------------------------

LAYER_MANIFEST = {
    "packages": {"adapters": 5, "flows": 3},
    "module_overrides": {},
    "root_modules": {"leaf.py": 5, "workflow.py": 3, "cli.py": 2},
    "allow": {},
}


def layers_from(**overrides) -> ilr.Layers:
    payload = dict(LAYER_MANIFEST)
    payload.update(overrides)
    return ilr.load_layers_payload(payload)


def analysis_of(tmp_path: Path, files: dict[str, str]) -> tuple[ilr.Analysis, list[str]]:
    for rel, text in files.items():
        path = tmp_path / "sms_tool" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    _files, modules, _is_package = ilr._index(tmp_path)
    return ilr.analyze(tmp_path), list(modules)


def test_an_inner_module_importing_an_outer_one_is_a_violation(tmp_path):
    analysis, modules = analysis_of(
        tmp_path,
        {
            "__init__.py": "",
            "leaf.py": "from .workflow import thing\n",
            "workflow.py": "thing = 1\n",
        },
    )
    unclassified, allowed, unallowed = ilr.direction_violations(analysis, layers_from(), modules)
    assert unclassified == []
    assert allowed == []
    assert [edge.key for edge in unallowed] == ["sms_tool.leaf -> sms_tool.workflow"]


def test_an_outer_module_importing_an_inner_one_is_legal(tmp_path):
    analysis, modules = analysis_of(
        tmp_path,
        {
            "__init__.py": "",
            "leaf.py": "thing = 1\n",
            "cli.py": "from .leaf import thing\n",
        },
    )
    _unclassified, _allowed, unallowed = ilr.direction_violations(analysis, layers_from(), modules)
    assert unallowed == []


def test_same_layer_edges_are_legal(tmp_path):
    analysis, modules = analysis_of(
        tmp_path,
        {
            "__init__.py": "",
            "adapters/__init__.py": "",
            "adapters/a.py": "from .b import thing\n",
            "adapters/b.py": "thing = 1\n",
        },
    )
    _unclassified, _allowed, unallowed = ilr.direction_violations(analysis, layers_from(), modules)
    assert unallowed == []


def test_an_allow_entry_absorbs_a_documented_inward_edge(tmp_path):
    analysis, modules = analysis_of(
        tmp_path,
        {
            "__init__.py": "",
            "leaf.py": "from .workflow import thing\n",
            "workflow.py": "thing = 1\n",
        },
    )
    layers = layers_from(
        allow={
            "sms_tool.leaf -> sms_tool.workflow": {
                "reason": "the leaf is the documented facade for this workflow",
                "owner": "sms_tool/leaf.py",
            }
        }
    )
    _unclassified, allowed, unallowed = ilr.direction_violations(analysis, layers, modules)
    assert unallowed == []
    assert [edge.key for edge in allowed] == ["sms_tool.leaf -> sms_tool.workflow"]


def test_a_module_no_rule_claims_is_reported(tmp_path):
    analysis, modules = analysis_of(
        tmp_path,
        {
            "__init__.py": "",
            "unclaimed.py": "thing = 1\n",
        },
    )
    unclassified, _allowed, _unallowed = ilr.direction_violations(analysis, layers_from(), modules)
    assert unclassified == ["sms_tool.unclaimed"]


def test_a_same_directory_inward_edge_is_still_checked(tmp_path):
    """A package __init__ importing its own higher-layer submodule never crosses a
    directory boundary, so the per-pair ratchet cannot see it -- the layer check must."""

    analysis, modules = analysis_of(
        tmp_path,
        {
            "__init__.py": "",
            "adapters/__init__.py": "from .high import thing\n",
            "adapters/high.py": "thing = 1\n",
        },
    )
    layers = layers_from(module_overrides={"adapters/high": 3})
    _unclassified, _allowed, unallowed = ilr.direction_violations(analysis, layers, modules)
    assert [edge.key for edge in unallowed] == ["sms_tool.adapters -> sms_tool.adapters.high"]


def test_a_layer_outside_one_to_five_is_rejected():
    with pytest.raises(ValueError, match="layer 1..5"):
        layers_from(root_modules={"leaf.py": 9})


def test_an_allow_entry_needs_a_written_reason():
    with pytest.raises(ValueError, match="at least 5 words"):
        layers_from(allow={"sms_tool.a -> sms_tool.b": {"reason": "because"}})


def test_the_committed_manifest_claims_every_module():
    layers = ilr.load_layers()
    _files, modules, _is_package = ilr._index(ROOT)
    assert [m for m in modules if m != "sms_tool" and ilr.layer_of(m, layers) is None] == []


def test_the_committed_tree_has_no_unallowed_inward_edge():
    layers = ilr.load_layers()
    _files, modules, _is_package = ilr._index(ROOT)
    _unclassified, _allowed, unallowed = ilr.direction_violations(ilr.analyze(ROOT), layers, list(modules))
    assert unallowed == []
