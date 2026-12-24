"""Pin the installer's ownership guard (issue #44).

The 2026-12-23 report: installed into an existing software parent directory
(``D:\\ruan_jian``), the installer did not create a product subdirectory, and the
generated ``Uninstall.cmd`` recursively deleted the whole parent because its
delete command had no ownership check. Deleting a user's directory tree is not a
failure anything else in the suite can see, so the three pieces that stop it are
pinned here as source assertions on ``scripts/installer/Program.cs``.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "scripts" / "installer" / "Program.cs"


def _source() -> str:
    return PROGRAM.read_text(encoding="utf-8")


def test_install_dir_gets_the_product_subdirectory() -> None:
    source = _source()
    assert "private static string ResolveInstallDir(" in source, (
        "ResolveInstallDir is the one place that names the install dir"
    )
    assert "Path.Combine(full, AppName)" in source, "a chosen parent folder must get the product subdirectory appended"
    assert "string installDir = ResolveInstallDir(options.InstallDir);" in source, (
        "Install must use ResolveInstallDir, not the raw /DIR= value"
    )


def test_install_writes_the_ownership_marker() -> None:
    source = _source()
    assert 'InstallMarkerFile = ".gpt-register-tool"' in source
    assert "File.WriteAllLines(markerPath, new[] { AppName, installDir });" in source


def test_install_refuses_a_foreign_non_empty_directory() -> None:
    source = _source()
    assert "Refusing to install into the non-empty directory" in source
    assert "!File.Exists(markerPath) && Directory.EnumerateFileSystemEntries(installDir).Any()" in source


def test_uninstaller_deletes_only_after_the_marker_check() -> None:
    source = _source()
    uninstaller = source[source.index("private static void WriteUninstaller(") :]
    uninstaller = uninstaller[: uninstaller.index("private static void CreateShortcut(")]
    assert "Remove-Item -LiteralPath $d -Recurse -Force" in uninstaller
    guard_at = uninstaller.index("Test-Path -LiteralPath (Join-Path $d '")
    delete_at = uninstaller.index("Remove-Item -LiteralPath $d -Recurse -Force")
    assert guard_at < delete_at, "the marker check must come before the recursive delete"
    assert "Refusing to delete" in uninstaller
