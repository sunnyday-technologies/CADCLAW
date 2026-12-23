"""Smoke-test an installed CADCLAW distribution outside its source checkout."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from importlib import import_module, metadata
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import sysconfig


EXPECTED_ENTRY_POINTS = {
    "cadclaw": "cadclaw_cli.main:main",
    "cadclaw-mcp": "cadclaw_mcp.server:main",
}
FORBIDDEN_FILE_SUFFIXES = {".key", ".pem", ".p12", ".pfx"}
FORBIDDEN_FILE_PARTS = {".env", ".git", "_private"}
EXPECTED_LAUNCHER_NAMES = {
    "cadclaw",
    "cadclaw.exe",
    "cadclaw-mcp",
    "cadclaw-mcp.exe",
}
FIRST_PARTY_MODULE_ROOTS = frozenset(
    {"cadclaw", "cadclaw_cli", "cadclaw_mcp", "cadharness"}
)


def is_within(path: Path, root: Path) -> bool:
    resolved = path.resolve()
    root = root.resolve()
    return resolved == root or root in resolved.parents


def validate_installed_file_name(name: str) -> None:
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or (path.parts and path.parts[0].endswith(":")):
        raise RuntimeError(f"unsafe installed distribution path: {name}")
    if ".." in path.parts:
        remainder = list(path.parts)
        while remainder and remainder[0] == "..":
            remainder.pop(0)
        is_declared_launcher = (
            len(remainder) == 2
            and remainder[0].casefold() in {"bin", "scripts"}
            and remainder[1].casefold() in EXPECTED_LAUNCHER_NAMES
        )
        if not is_declared_launcher:
            raise RuntimeError(f"unsafe installed distribution path: {name}")
    lowered = {part.casefold() for part in path.parts}
    if lowered & FORBIDDEN_FILE_PARTS or path.suffix.casefold() in FORBIDDEN_FILE_SUFFIXES:
        raise RuntimeError(f"forbidden installed distribution path: {name}")


def _lexical_absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))


def validate_owned_path(path: Path, environment_root: Path, label: str) -> Path:
    """Require an existing, non-symlinked path below the selected environment."""
    lexical = _lexical_absolute(path)
    root = _lexical_absolute(environment_root)
    try:
        relative = lexical.relative_to(root)
    except ValueError as exc:
        raise RuntimeError(f"{label} left the selected environment") from exc
    current = root
    if current.is_symlink():
        raise RuntimeError(f"{label} traverses a symbolic link")
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise RuntimeError(f"{label} traverses a symbolic link")
    if not lexical.exists():
        raise RuntimeError(f"{label} is unavailable")
    resolved = lexical.resolve()
    if not is_within(resolved, environment_root):
        raise RuntimeError(f"{label} resolved outside the selected environment")
    return resolved


def selected_console_entry_points(distribution: metadata.Distribution) -> dict[str, str]:
    selected = [
        entry
        for entry in distribution.entry_points
        if entry.group == "console_scripts" and entry.name in EXPECTED_ENTRY_POINTS
    ]
    names = [entry.name for entry in selected]
    if len(names) != len(set(names)):
        raise RuntimeError("selected distribution has duplicate console-script names")
    return {entry.name: entry.value for entry in selected}


def validate_loaded_first_party_modules(
    manifest_paths: set[Path],
    environment_root: Path,
    modules: Mapping[str, object] | None = None,
) -> int:
    """Bind every loaded first-party module to the selected wheel manifest."""
    checked = 0
    for name, module in sorted((modules or sys.modules).items()):
        if name.split(".", 1)[0] not in FIRST_PARTY_MODULE_ROOTS:
            continue
        origin_value = getattr(module, "__file__", None)
        if not origin_value:
            raise RuntimeError(f"first-party module has no file origin: {name}")
        origin = validate_owned_path(
            Path(origin_value), environment_root, f"first-party module {name}"
        )
        if origin not in manifest_paths:
            raise RuntimeError(
                f"first-party module is absent from selected distribution manifest: {name}"
            )
        checked += 1
    return checked


def installed_launcher_paths(environment_root: Path) -> dict[str, Path]:
    scripts_root = validate_owned_path(
        Path(sysconfig.get_path("scripts")),
        environment_root,
        "installed scripts directory",
    )
    suffix = ".exe" if sys.platform == "win32" else ""
    return {
        name: scripts_root / f"{name}{suffix}" for name in EXPECTED_ENTRY_POINTS
    }


def run_help(launcher: Path, arguments: list[str], cwd: Path) -> None:
    completed = subprocess.run(
        [str(launcher), *arguments],
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0 or "usage:" not in completed.stdout.casefold():
        raise RuntimeError(f"safe CLI help smoke failed: {' '.join(arguments)}")


def smoke(source_root: Path) -> dict[str, object]:
    source_root = source_root.resolve()
    if is_within(Path.cwd(), source_root):
        raise RuntimeError("installed smoke must run outside the source checkout")

    cadclaw = import_module("cadclaw")
    for module_name in ("cadclaw_cli.main", "cadclaw_mcp.server", "cadharness"):
        import_module(module_name)
    from cadclaw.findings import ConfidenceBudget, Finding, Report, Severity

    distribution = metadata.distribution("cadclaw")
    validate_owned_path(
        Path(distribution.locate_file("")),
        Path(sys.prefix),
        "selected distribution root",
    )
    if distribution.version != cadclaw.__version__:
        raise RuntimeError("installed metadata and package versions differ")
    files = list(distribution.files or ())
    if not files:
        raise RuntimeError("installed distribution does not expose a file manifest")
    manifest_paths: set[Path] = set()
    for item in files:
        validate_installed_file_name(str(item))
        located = validate_owned_path(
            Path(distribution.locate_file(item)),
            Path(sys.prefix),
            f"installed distribution file {item}",
        )
        manifest_paths.add(located)

    direct_url_files = [item for item in files if item.name == "direct_url.json"]
    for item in direct_url_files:
        direct_url = json.loads(distribution.locate_file(item).read_text(encoding="utf-8"))
        if direct_url.get("dir_info", {}).get("editable") is True:
            raise RuntimeError("editable installation is not valid package evidence")

    entry_points = selected_console_entry_points(distribution)
    if entry_points != EXPECTED_ENTRY_POINTS:
        raise RuntimeError("installed console-script targets differ from metadata contract")

    launchers = installed_launcher_paths(Path(sys.prefix))
    for name, launcher in launchers.items():
        resolved_launcher = validate_owned_path(
            launcher, Path(sys.prefix), f"installed launcher {name}"
        )
        if resolved_launcher not in manifest_paths:
            raise RuntimeError(
                f"installed launcher is absent from selected distribution manifest: {name}"
            )

    for help_arguments in (
        ["--help"],
        ["assemble", "--help"],
        ["inspect", "--help"],
        ["doctor", "--help"],
    ):
        run_help(launchers["cadclaw"], help_arguments, Path.cwd())

    report = Report(
        findings=[
            Finding(
                id="package.smoke",
                category="package",
                severity=Severity.PASS,
                message="installed distribution smoke passed",
            )
        ],
        confidence_budget=ConfidenceBudget(
            checked=["installed report JSON serialization"],
            not_checked=["physical design validation"],
        ),
    )
    serialized = json.loads(json.dumps(report.to_dict(), sort_keys=True))
    if serialized["overall"] != "pass" or serialized["schema_version"] != "0.7":
        raise RuntimeError("installed Report serialization contract failed")

    first_party_modules_checked = validate_loaded_first_party_modules(
        manifest_paths, Path(sys.prefix)
    )

    return {
        "schema": "cadclaw.installed_distribution_smoke.v2",
        "accepted": True,
        "version": distribution.version,
        "editable": False,
        "source_origin_rejected": True,
        "installed_files_checked": len(files),
        "selected_distribution_root_verified": True,
        "first_party_modules_checked": first_party_modules_checked,
        "entry_points": sorted(entry_points),
        "cli_launcher_exercised": True,
        "mcp_launcher_present": True,
        "safe_cli_help_commands": 4,
        "mcp_server_started": False,
        "report_serialization": "pass",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args(argv)
    try:
        result = smoke(arguments.source_root)
    except BaseException as exc:
        result = {
            "schema": "cadclaw.installed_distribution_smoke.v2",
            "accepted": False,
            "error": {"type": type(exc).__name__, "details_retained": False},
        }
    arguments.output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0 if result["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
