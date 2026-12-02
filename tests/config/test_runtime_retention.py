"""``scripts/runtime_retention.py`` — planner correctness + safety rails.

The dangerous failure mode for a retention tool is deleting live state, so the
tests here are weighted toward the *veto* logic rather than the happy path.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from scripts.runtime_retention import (
    NEVER_DELETE,
    RELOCATE_DIRNAME,
    RULES,
    Rule,
    is_protected,
    main,
    plan_retention,
    purge_relocated,
    relocate,
)

ROOT = Path(__file__).resolve().parent.parent.parent
DAY = 86400.0


def _touch(path: Path, age_days: float, size: int = 4) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    when = time.time() - age_days * DAY
    os.utime(path, (when, when))
    return path


class IsProtected(unittest.TestCase):
    """The veto list is the whole safety story -- test it exhaustively."""

    def test_every_never_delete_entry_is_vetoed(self):
        self.assertGreater(len(NEVER_DELETE), 5, "veto list looks empty")
        for name in NEVER_DELETE:
            with self.subTest(name=name):
                self.assertTrue(
                    is_protected(name),
                    f"{name} is in NEVER_DELETE but is_protected() says no",
                )

    def test_database_files_are_vetoed_anywhere(self):
        for rel in ("accounts.sqlite3", "nested/dir/state.db", "a/b/c.sqlite3"):
            with self.subTest(rel=rel):
                self.assertTrue(is_protected(rel))

    def test_top_level_lock_is_vetoed(self):
        """``paypal_proxy_state.json.lock`` guards live state."""
        self.assertTrue(is_protected("paypal_proxy_state.json.lock"))

    def test_batch_gate_lock_is_NOT_vetoed(self):
        """Regression lock for a real bug.

        An early revision vetoed every ``.lock``, which protected all 3,949
        ``payment_batch_locks/gates/<batch>/slot-0.lock`` files -- the single
        largest target this tool exists to retire. The dry run reported 33
        candidates instead of ~3,100.
        """
        rel = "payment_batch_locks/gates/payment-batch-gcash_20260819_112844_2f88ff/slot-0.lock"
        self.assertFalse(
            is_protected(rel),
            "batch gate locks must NOT be vetoed -- they are the main target",
        )

    def test_ordinary_output_is_not_vetoed(self):
        for rel in (
            "payment_batches/gcash_20260802_191050.json",
            "app_20260908.log",
            "mailbox_imports/report.json",
        ):
            with self.subTest(rel=rel):
                self.assertFalse(is_protected(rel))


class RuleMatching(unittest.TestCase):
    def test_dir_rule_matches_whole_subtree(self):
        rule = Rule("t", 1, "", match_dir="payment_batch_locks")
        self.assertTrue(
            rule.matches("payment_batch_locks/gates/b/slot-0.lock"),
        )
        self.assertFalse(rule.matches("payment_batches/x.json"))

    def test_non_recursive_name_rule_only_matches_top_level(self):
        rule = Rule("t", 1, "", match_name="*.log", recursive=False)
        self.assertTrue(rule.matches("app_20260908.log"))
        self.assertFalse(rule.matches("logs/app_20260908.log"))

    def test_recursive_name_rule_matches_nested(self):
        rule = Rule("t", 1, "", match_name="*scan*.json")
        self.assertTrue(rule.matches("nested/deep/promotion_scan.json"))

    def test_operation_gate_rule_spares_the_idempotency_record(self):
        """``payment_operations/<hash>.json`` is idempotency state, not litter.

        It is the record that tells a retry whether replaying is allowed;
        retiring it on age alone would quietly make retries unsafe.  The rule
        has to be anchored on ``*.lock`` under ``gates/`` for exactly this
        reason -- dropping ``match_name`` must turn this test red.
        """
        rule = next(r for r in RULES if r.name == "empty payment-operation gate locks")
        self.assertTrue(
            rule.matches("payment_operations/gates/payment-operation-abc/slot-0.lock"),
            "sentinel: the rule must still reach the empty gate locks",
        )
        self.assertFalse(
            rule.matches("payment_operations/deadbeef.json"),
            "the idempotency record must never be retired",
        )
        self.assertFalse(rule.matches("payment_operations/gates/h/state.json"))

    def test_the_rotated_trail_matches_and_the_live_one_stays_protected(self):
        """Rotation bounds the trail; it must not make the live file deletable.

        ``payment_link_runs.jsonl`` is reconciliation state, so it stays in
        ``NEVER_DELETE``. The archives ``pay_link/persistence.py`` writes are
        rotated history and are the only part that ages out.
        """
        rule = next(r for r in RULES if r.name == "rotated payment run trails")
        self.assertTrue(rule.matches("payment_link_runs.20261020T120000Z.jsonl"))
        self.assertTrue(rule.matches("payment_link_runs.20261020T120000Z-1.jsonl"))
        self.assertFalse(
            rule.matches("payment_link_runs.jsonl"),
            "the live trail must never be swept -- it is the current reconciliation state",
        )
        self.assertTrue(is_protected("payment_link_runs.jsonl"))

    def test_every_rule_matches_something(self):
        """A rule that can never fire is dead weight and hides intent."""
        samples = {
            "empty batch gate locks": "payment_batch_locks/gates/b/slot-0.lock",
            "empty payment-operation gate locks": ("payment_operations/gates/payment-operation-abc123/slot-0.lock"),
            "browser profiles": "browser_profiles/camoufox/p/default/x.json",
            "per-batch payment artifacts": "payment_batches/gcash_1.json",
            "rotated payment run trails": "payment_link_runs.20261020T120000Z.jsonl",
            "one-off scan snapshots": "promotion_scan.json",
            "operator logs and scratch files": "app_20260908.log",
            "mailbox imports": "mailbox_imports/report.json",
            "transient credential scratch files": "tmp/pp_token_1234.txt",
            "upi diagnostic dumps": "upi_dumps/dump_001.json",
            "protocol payment logs": "protocol_payment/ideal/logs/run_001.log",
            "per-process backend logs": "logs/processes/4844/sms_tool.log",
        }
        for rule in RULES:
            with self.subTest(rule=rule.name):
                sample = samples.get(rule.name)
                self.assertIsNotNone(sample, f"no sample for rule {rule.name!r}")
                assert sample is not None  # narrows the Optional for the checker
                self.assertTrue(
                    rule.matches(sample),
                    f"rule {rule.name!r} does not match its own sample {sample!r}",
                )

    def test_every_sample_has_a_rule(self):
        """Mirror of the test above: a sample whose rule was renamed or
        dropped is silently ignored there -- exactly the failure mode that
        let the ``per-process backend logs`` sample sit unasserted for one
        round of edits. Samples are intent; require each to map to a live
        rule so the pair is checked in both directions.
        """
        names = {r.name for r in RULES}
        for name in (
            "empty batch gate locks",
            "empty payment-operation gate locks",
            "browser profiles",
            "per-batch payment artifacts",
            "one-off scan snapshots",
            "operator logs and scratch files",
            "mailbox imports",
            "transient credential scratch files",
            "upi diagnostic dumps",
            "protocol payment logs",
            "per-process backend logs",
        ):
            with self.subTest(name=name):
                self.assertIn(name, names)


class PlanRetention(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_old_files_are_planned_and_fresh_ones_are_not(self):
        _touch(self.root / "payment_batches" / "old.json", age_days=40)
        _touch(self.root / "payment_batches" / "fresh.json", age_days=2)
        items = {i.relpath: i for i in plan_retention(self.root)}
        self.assertIn("payment_batches/old.json", {i.replace("\\", "/") for i in items})
        self.assertNotIn("payment_batches/fresh.json", {i.replace("\\", "/") for i in items})

    def test_veto_outranks_a_rule_that_would_otherwise_fire(self):
        """The veto must win even where a rule covers the location.

        A first version of this test put the files at the **runtime root**,
        where no rule matches them -- so it passed whether or not the veto
        worked at all (proved by mutation: removing an entry from
        ``NEVER_DELETE`` left all 23 tests green). The files must live under a
        directory a rule actually covers, and a sentinel must confirm the rule
        really fires there -- otherwise the assertion is vacuous.
        """
        for name in ("accounts.sqlite3", "payment_link_runs.jsonl"):
            _touch(self.root / "payment_batches" / name, age_days=3650)
        _touch(self.root / "payment_batches" / "ordinary.json", age_days=3650)

        planned = {Path(i.relpath).name for i in plan_retention(self.root, min_age_days=0)}

        self.assertIn(
            "ordinary.json",
            planned,
            "sentinel: the rule must fire here, or the veto check below is vacuous",
        )
        for name in ("accounts.sqlite3", "payment_link_runs.jsonl"):
            with self.subTest(name=name):
                self.assertNotIn(name, planned, f"veto failed to protect {name} from a matching rule")

    def test_min_age_override_applies_to_every_rule(self):
        _touch(self.root / "payment_batches" / "mid.json", age_days=10)
        default = plan_retention(self.root)
        self.assertEqual([], default, "10d old batch file should survive the 30d rule")
        relaxed = plan_retention(self.root, min_age_days=5)
        self.assertEqual(1, len(relaxed), "min_age_days=5 should catch it")
        stricter = plan_retention(self.root, min_age_days=60)
        self.assertEqual([], stricter, "min_age_days=60 should spare it")

    def test_planner_never_returns_a_protected_path(self):
        """Invariant, not a sample: no rule may outrank the veto."""
        _touch(self.root / "accounts.sqlite3", age_days=999)
        _touch(self.root / "payment_batch_locks" / "gates" / "b" / "slot-0.lock", age_days=99)
        _touch(self.root / "payment_batches" / "old.json", age_days=99)
        for item in plan_retention(self.root, min_age_days=0):
            with self.subTest(rel=item.relpath):
                self.assertFalse(
                    is_protected(item.relpath),
                    f"planner proposed a protected path: {item.relpath}",
                )

    def test_missing_root_yields_empty_plan(self):
        self.assertEqual([], plan_retention(self.root / "nope"))

    def test_process_log_directories_are_retired_by_age(self):
        """``runtime/logs/processes/<pid>/`` grows per backend process and is
        never pruned by anything else (501 dirs / 117 MiB measured
        2026-10-17).  The rule must catch every file under a process dir and
        respect its age floor.
        """
        _touch(self.root / "logs" / "processes" / "4844" / "sms_tool.log", age_days=20)
        _touch(self.root / "logs" / "processes" / "4844" / "backend_stdout.jsonl", age_days=20)
        _touch(self.root / "logs" / "processes" / "9999" / "sms_tool.jsonl.1", age_days=2)
        planned = {i.relpath.replace("\\", "/") for i in plan_retention(self.root)}
        self.assertIn("logs/processes/4844/sms_tool.log", planned)
        self.assertIn("logs/processes/4844/backend_stdout.jsonl", planned)
        self.assertNotIn("logs/processes/9999/sms_tool.jsonl.1", planned)

    def test_shared_top_level_logs_are_historical_and_stay(self):
        """``runtime/logs/backend_stdout.log`` and friends predate the per-process
        split; docs/current/telemetry-and-runtime.md says they remain
        historical evidence and are not moved or deleted.
        """
        _touch(self.root / "logs" / "backend_stdout.log", age_days=999)
        _touch(self.root / "logs" / "sms_tool.jsonl.2", age_days=999)
        planned = {i.relpath.replace("\\", "/") for i in plan_retention(self.root, min_age_days=0)}
        self.assertNotIn("logs/backend_stdout.log", planned)
        self.assertNotIn("logs/sms_tool.jsonl.2", planned)

    def test_relocation_area_is_skipped(self):
        _touch(self.root / RELOCATE_DIRNAME / "stamp" / "x.json", age_days=999)
        self.assertEqual([], plan_retention(self.root, min_age_days=0))

    def test_plan_does_not_touch_the_filesystem(self):
        target = _touch(self.root / "payment_batches" / "old.json", age_days=99)
        before = target.stat().st_mtime
        plan_retention(self.root)
        self.assertTrue(target.exists())
        self.assertEqual(before, target.stat().st_mtime)


class ApplyAndPurge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_relocate_preserves_layout_and_is_reversible(self):
        src = _touch(self.root / "payment_batches" / "old.json", age_days=99)
        items = plan_retention(self.root)
        self.assertEqual(1, len(items))
        target = relocate(self.root, items, "20260909-000000")
        self.assertFalse(src.exists(), "source should have moved")
        moved = target / "payment_batches" / "old.json"
        self.assertTrue(moved.exists(), "layout must be preserved under the stamp")
        # Reversible by construction: the bytes are still on disk. The parent
        # directory was pruned (see the next test), so recreate it first.
        src.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(moved), str(src))
        self.assertTrue(src.exists())

    def test_relocate_prunes_directories_that_became_empty(self):
        """Otherwise retiring 3,949 gate locks would leave 3,949 empty dirs."""
        _touch(self.root / "payment_batch_locks" / "gates" / "b" / "slot-0.lock", age_days=99)
        gate_dir = self.root / "payment_batch_locks" / "gates" / "b"
        relocate(self.root, plan_retention(self.root), "20260909-000000")
        self.assertFalse(gate_dir.exists(), "emptied batch gate directory should be pruned")

    def test_purge_removes_relocated_trees(self):
        _touch(self.root / "payment_batches" / "old.json", age_days=99)
        relocate(self.root, plan_retention(self.root), "20260909-000000")
        self.assertEqual(1, purge_relocated(self.root))
        self.assertFalse((self.root / RELOCATE_DIRNAME / "20260909-000000").exists())


class SafetyRails(unittest.TestCase):
    """The tool must stay an operator tool and stay opt-in."""

    def test_no_production_module_imports_it(self):
        """No production module may *import* the planner.

        Parsed, not grepped. A docstring may legitimately name the planner --
        ``pay_link/persistence.py`` rotates the trail this tool later sweeps, and
        says so -- while a substring search cannot tell prose from an import.
        What is still flagged: an ``Import`` / ``ImportFrom`` naming the module,
        and a call whose string argument names it (``importlib.import_module(
        "runtime_retention")``), which is how a dynamic import would sneak in.
        """
        hits: list[str] = []
        for base in ("sms_tool", "services"):
            for path in (ROOT / base).rglob("*.py"):
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
                except (OSError, SyntaxError):
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        found = any("runtime_retention" in alias.name for alias in node.names)
                    elif isinstance(node, ast.ImportFrom):
                        found = "runtime_retention" in (node.module or "")
                    elif isinstance(node, ast.Call):
                        found = any(
                            isinstance(arg, ast.Constant)
                            and isinstance(arg.value, str)
                            and "runtime_retention" in arg.value
                            for arg in node.args
                        )
                    else:
                        continue
                    if found:
                        hits.append(str(path.relative_to(ROOT)))
                        break
        self.assertEqual(
            [],
            hits,
            "retention must never run on a registration/payment hot path",
        )

    def test_cli_defaults_to_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _touch(root / "payment_batches" / "old.json", age_days=99)
            code = main(["--root", str(root)])
            self.assertEqual(0, code)
            self.assertFalse(
                (root / RELOCATE_DIRNAME).exists(),
                "default invocation must not move anything",
            )
            self.assertTrue((root / "payment_batches" / "old.json").exists())

    def test_cli_reports_nothing_to_do_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(0, main(["--root", tmp]))

    def test_orphan_sessions_and_checkpoints_report_is_read_only(self):
        import sqlite3

        from scripts.runtime_retention import report_orphan_sessions_and_checkpoints

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime_dir = root / "runtime"
            sessions_dir = root / "sessions"
            runtime_dir.mkdir()
            sessions_dir.mkdir()

            tracked = sessions_dir / "session_tracked.json"
            orphan = sessions_dir / "session_orphan.json"
            tracked.write_text('{"email": "tracked@example.test"}', encoding="utf-8")
            orphan.write_text('{"email": "orphan@example.test"}', encoding="utf-8")

            db_path = runtime_dir / "accounts.sqlite3"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("CREATE TABLE accounts (email TEXT, json_path TEXT)")
                conn.execute("CREATE TABLE registration_checkpoints (email TEXT, state TEXT, updated_at INTEGER)")
                conn.execute("INSERT INTO accounts VALUES (?, ?)", ("tracked@example.test", str(tracked)))
                old_ts = int(time.time()) - 10 * 86400
                conn.execute(
                    "INSERT INTO registration_checkpoints VALUES (?, ?, ?)",
                    ("stale@example.test", "mailbox_ready", old_ts),
                )
                conn.commit()
            finally:
                conn.close()

            report = report_orphan_sessions_and_checkpoints(runtime_dir, sessions_dir=sessions_dir)
            self.assertEqual(report["total_sessions"], 2)
            self.assertEqual(report["orphan_sessions"], 1)
            self.assertEqual(report["total_checkpoints"], 1)
            self.assertEqual(report["stale_checkpoints"], 1)
            # Read-only guarantee: neither the orphan file nor the DB row was deleted.
            self.assertTrue(orphan.exists())
            conn = sqlite3.connect(str(db_path))
            try:
                remaining = conn.execute("SELECT COUNT(*) FROM registration_checkpoints").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(remaining, 1)


class CliSmoke(unittest.TestCase):
    def test_module_runs_as_a_script(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "runtime_retention.py"), "--help"],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("--apply", proc.stdout)


if __name__ == "__main__":
    unittest.main()
