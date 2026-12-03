"""Contract for ``scripts/leak_scan.py`` and ``.gitleaks.toml``.

The gate this pins is the only one that can see **history**; every other secret
gate reads tracked content. Two regressions matter, and they pull in opposite
directions:

* **It must not silently pass.** A wrapper that returns 0 when gitleaks is absent
  is worse than no gate -- it reports green without scanning. The version of that
  bug already shipped once in this repository: ``scan_hardcoded_secrets.py``
  computed its ``ROOT`` with three ``dirname`` calls, resolved to the parent of
  the checkout, found none of its scan directories, scanned nothing, and exited
  0 on every CI run until 2026-09-01. ``test_missing_binary_fails_instead_of_skipping``
  pins the exit code, not the message.
* **It must not become a rubber stamp.** Tuning the allowlist until the repo is
  green is easy; the tuning is only correct if a real credential still fails.
  ``test_config_flags_real_credentials`` builds throwaway repositories containing
  one credential of each class this project actually holds and asserts each is
  caught by id. It runs whenever the pinned binary is installed -- the ``secrets``
  CI job installs it, so this is a real check there rather than a skipped test.

The allowlist itself is pinned by ``test_allowlist_stays_narrow``: deleting a
vendor rule or widening a path exemption has to be a deliberate edit here too.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import tomllib
import typing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / ".gitleaks.toml"
SCRIPT = ROOT / "scripts" / "leak_scan.py"

_spec = importlib.util.spec_from_file_location("leak_scan", SCRIPT)
assert _spec is not None and _spec.loader is not None
leak_scan = typing.cast(typing.Any, importlib.util.module_from_spec(_spec))
_spec.loader.exec_module(leak_scan)

#: One probe per credential class this repository actually holds. Values are
#: synthetic but shaped exactly like the real formats, because gitleaks matches
#: on shape. They are assembled from fragments so that this file -- which the
#: fast staged gate also scans -- does not itself trip the gate it tests.
PROBES = {
    "aws-access-token": "AKIA" + "Z7Q2XKLM3NP4RT6V",
    "github-pat": "ghp_" + "16C7e42F292c6912E7710c838347Ae178B4a",
    "stripe-access-token": "sk_live_" + "51H8xQ2KZq9mNvB3fT7wYpLdR8sEaC6u",
    "cfat-vendor-token": "cfat_" + "8Hq2LmN5pR7tV9xY3bC6dF1gJ4kM0sW8eA2zQ",
    "proxy-credentials-url": "PROXY = 'http://prov" + "user77:x9Kq2mRz@eu.gw.proxylane.dev:10000'",
}


def test_missing_binary_fails_instead_of_skipping(monkeypatch: pytest.MonkeyPatch) -> None:
    """No gitleaks, no green. The gate must refuse, not shrug."""
    monkeypatch.setenv("LEAK_SCAN_GITLEAKS", "")
    monkeypatch.setattr(leak_scan, "find_gitleaks", lambda: None)
    assert leak_scan.scan(history=True) != 0


def test_config_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """A scan without the tuned config would run on bare defaults and drown."""
    monkeypatch.setattr(leak_scan, "CONFIG", ROOT / "_no_such_config.toml")
    assert leak_scan.scan(history=True) != 0


def test_checksum_lookup_selects_the_exact_asset() -> None:
    """``windows_x64`` must not be satisfied by another asset's digest."""
    checksums = (
        "1111  gitleaks_8.30.1_windows_arm64.zip\n"
        "2222  gitleaks_8.30.1_windows_x64.zip\n"
        "3333  gitleaks_8.30.1_linux_x64.tar.gz\n"
    )
    assert leak_scan._expected_digest("gitleaks_8.30.1_windows_x64.zip", checksums) == "2222"


def test_checksum_lookup_refuses_an_unlisted_asset() -> None:
    """An unpublished digest must stop the install rather than skip the check."""
    with pytest.raises(SystemExit):
        leak_scan._expected_digest("gitleaks_9.9.9_windows_x64.zip", "1111  something_else.zip\n")


def test_print_version_matches_the_config_release() -> None:
    """The pin is single-sourced; a stray copy would drift (see AGENTS.md)."""
    assert leak_scan.GITLEAKS_VERSION in leak_scan.RELEASE_URL


def test_allowlist_stays_narrow() -> None:
    """The tuning may exempt public-identifier *classes* -- not the vendor rules."""
    config = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    rule_ids = {rule["id"] for rule in config.get("rules", [])}
    # The two formats upstream does not ship, and the reason this repository
    # needs its own rules at all.
    assert {"cfat-vendor-token", "proxy-credentials-url"} <= rule_ids
    # A path exemption for this repository's fixture trees is deliberate; an
    # exemption for the whole repository would make the scan meaningless.
    paths = config["allowlist"]["paths"]
    assert not any(pattern.strip("^$") in {"", "."} for pattern in paths)
    assert all(pattern for pattern in paths)


def _git_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """Build a throwaway repository holding *files* in one commit."""
    repo = tmp_path / "probe"
    repo.mkdir()
    for name, body in files.items():
        (repo / name).write_text(body, encoding="utf-8")
    for command in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "probe"],
    ):
        subprocess.run(["git", *command], cwd=str(repo), check=True, capture_output=True)
    return repo


@pytest.mark.skipif(leak_scan.find_gitleaks() is None, reason="needs the pinned gitleaks binary")
def test_config_flags_real_credentials(tmp_path: Path) -> None:
    """Every credential class this project holds must still fail the scan."""
    repo = _git_repo(tmp_path, {"app.py": "\n".join(PROBES.values()) + "\n"})
    report = tmp_path / "report.json"
    completed = subprocess.run(
        [
            leak_scan.find_gitleaks(),
            "git",
            "-c",
            str(CONFIG),
            "--no-banner",
            "--log-level",
            "warn",
            "--log-opts=--all",
            "--report-format=json",
            f"--report-path={report}",
            str(repo),
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode != 0, "the scan passed a repository full of real credential shapes"
    caught = {finding["RuleID"] for finding in json.loads(report.read_text(encoding="utf-8"))}
    assert set(PROBES) <= caught, f"allowlist swallowed real credentials: {sorted(set(PROBES) - caught)}"


@pytest.mark.skipif(leak_scan.find_gitleaks() is None, reason="needs the pinned gitleaks binary")
def test_public_identifiers_do_not_fail_the_scan(tmp_path: Path) -> None:
    """The false-positive classes must stay exempt, or the gate gets bypassed.

    A gate that flags hCaptcha *site* keys and Stripe publishable keys is one
    people learn to run with ``--no-verify`` -- which is the same as no gate.
    """
    repo = _git_repo(
        tmp_path,
        {
            "site.py": (
                "_HCAPTCHA_SITE_KEY = '10000000-ffff-ffff-ffff-000000000001'\n"
                "PUBLISHABLE = 'pk_live_51H8xQ2KZq9mNvB3fT7wYpLdR8sEaC6u'\n"
                "CLIENT = 'oauth_client_id', '1234567890-abcdefghijklmnop.apps.googleusercontent.com'\n"
            ),
            "fixture.json": '{"url": "http://user-region-us-sid-1111:pw@good.example:8080"}\n',
        },
    )
    completed = subprocess.run(
        [
            leak_scan.find_gitleaks(),
            "git",
            "-c",
            str(CONFIG),
            "--no-banner",
            "--log-level",
            "warn",
            "--log-opts=--all",
            str(repo),
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, f"false positive on public identifiers:\n{completed.stdout}"
