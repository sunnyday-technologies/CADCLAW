"""Build and validate CADCLAW wheel/sdist artifacts outside the source tree."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import site
import subprocess
import stat
import sys
import tarfile
import time
import venv
import zipfile

from run_software_tests import run_bounded, sanitized_environment


FORBIDDEN_PARTS = {".env", ".git", "_private"}
FORBIDDEN_SUFFIXES = {".key", ".pem", ".p12", ".pfx"}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_within(path: Path, root: Path) -> bool:
    path = path.resolve()
    root = root.resolve()
    return path == root or root in path.parents


def validate_member_name(name: str) -> None:
    path = PurePosixPath(name.replace("\\", "/"))
    if (
        path.is_absolute()
        or ".." in path.parts
        or (path.parts and path.parts[0].endswith(":"))
    ):
        raise RuntimeError(f"unsafe archive member path: {name}")
    lowered = {part.casefold() for part in path.parts}
    if lowered & FORBIDDEN_PARTS or path.suffix.casefold() in FORBIDDEN_SUFFIXES:
        raise RuntimeError(f"forbidden archive member path: {name}")


def inspect_distribution(path: Path) -> dict[str, object]:
    members: list[str]
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if any(stat.S_ISLNK(entry.external_attr >> 16) for entry in entries):
                raise RuntimeError("wheel contains a symbolic-link member")
            members = [entry.filename for entry in entries]
            if len(members) != len(set(members)):
                raise RuntimeError("wheel contains duplicate member names")
            _validate_wheel_record(archive, members)
    elif path.name.endswith(".tar.gz"):
        with tarfile.open(path, "r:gz") as archive:
            entries = archive.getmembers()
            if any(entry.issym() or entry.islnk() or entry.isdev() for entry in entries):
                raise RuntimeError("sdist contains a link or device member")
            members = [entry.name for entry in entries]
    else:
        raise RuntimeError(f"unsupported distribution artifact: {path.name}")
    for member in members:
        validate_member_name(member)
    normalized = [member.replace("\\", "/") for member in members]
    if not any(name.endswith("/cadclaw/__init__.py") or name == "cadclaw/__init__.py" for name in normalized):
        raise RuntimeError("distribution is missing cadclaw/__init__.py")
    if path.suffix == ".whl" and not any(name.endswith(".dist-info/METADATA") for name in normalized):
        raise RuntimeError("wheel is missing core metadata")
    if path.name.endswith(".tar.gz") and not any(name.endswith("/pyproject.toml") for name in normalized):
        raise RuntimeError("sdist is missing pyproject.toml")
    return {
        "name": path.name,
        "sha256": sha256(path),
        "members_checked": len(members),
    }


def _validate_wheel_record(archive: zipfile.ZipFile, members: list[str]) -> None:
    files = {name for name in members if not name.endswith("/")}
    records = [name for name in files if name.endswith(".dist-info/RECORD")]
    if len(records) != 1:
        raise RuntimeError("wheel must contain exactly one RECORD")
    record_name = records[0]
    rows = list(csv.reader(io.StringIO(archive.read(record_name).decode("utf-8"))))
    if any(len(row) != 3 for row in rows):
        raise RuntimeError("wheel RECORD has a malformed row")
    by_name = {row[0]: row[1:] for row in rows}
    if len(by_name) != len(rows) or set(by_name) != files:
        raise RuntimeError("wheel RECORD coverage is incomplete or duplicated")
    for name, (digest_record, size_record) in by_name.items():
        if name == record_name:
            if digest_record or size_record:
                raise RuntimeError("wheel RECORD self-entry must be unhashed")
            continue
        content = archive.read(name)
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode(
            "ascii"
        ).rstrip("=")
        if digest_record != f"sha256={digest}" or size_record != str(len(content)):
            raise RuntimeError(f"wheel RECORD integrity mismatch: {name}")


def extract_git_archive(archive_path: Path, destination: Path) -> None:
    with tarfile.open(archive_path, "r:") as archive:
        entries = archive.getmembers()
        for entry in entries:
            validate_member_name(entry.name)
            if entry.issym() or entry.islnk() or entry.isdev():
                raise RuntimeError("git archive contains an unsupported link or device")
        archive.extractall(destination)


def environment_python(environment: Path) -> Path:
    if sys.platform == "win32":
        return environment / "Scripts" / "python.exe"
    return environment / "bin" / "python"


def environment_site_packages(environment: Path) -> Path:
    if sys.platform == "win32":
        return environment / "Lib" / "site-packages"
    return environment / "lib" / (
        f"python{sys.version_info.major}.{sys.version_info.minor}"
    ) / "site-packages"


def approved_dependency_roots(source_root: Path) -> list[Path]:
    """Find caller-managed dependency roots without admitting source paths."""
    roots: list[Path] = []
    for raw_path in site.getsitepackages():
        path = Path(raw_path).resolve()
        if path.is_dir() and not is_within(path, source_root) and path not in roots:
            roots.append(path)
    if not roots:
        raise RuntimeError("no approved dependency site-packages root is available")
    return roots


def build_and_validate(source_root: Path, output_root: Path) -> dict[str, object]:
    source_root = source_root.resolve()
    output_root = output_root.resolve()
    if is_within(output_root, source_root):
        raise RuntimeError("package output root must be outside the source checkout")
    output_root.mkdir(parents=True, exist_ok=True)
    tracked_status = subprocess.check_output(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(source_root),
            "status",
            "--porcelain",
            "--untracked-files=no",
        ],
        text=True,
        timeout=30,
    ).strip()
    if tracked_status:
        raise RuntimeError("package validation requires a clean tracked checkout")
    commit = subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(source_root), "rev-parse", "HEAD"],
        text=True,
        timeout=30,
    ).strip()
    run_root = output_root / f"run-{commit[:12]}-{int(time.time())}"
    run_root.mkdir()
    archive_path = run_root / "source.tar"
    subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(source_root),
            "archive",
            "--format=tar",
            "-o",
            str(archive_path),
            "HEAD",
        ],
        check=True,
        timeout=120,
    )
    source_copy = run_root / "source"
    source_copy.mkdir()
    extract_git_archive(archive_path, source_copy)

    environment_policy = sanitized_environment(run_root / "child-temp")
    env = environment_policy.values
    env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    dependency_roots = approved_dependency_roots(source_root)
    dist = run_root / "dist"
    dist.mkdir()
    build = run_bounded(
        [
            sys.executable,
            "-m",
            "build",
            "--no-isolation",
            "--sdist",
            "--wheel",
            "--outdir",
            str(dist),
            str(source_copy),
        ],
        cwd=run_root,
        env=env,
        timeout_seconds=900,
        log_path=run_root / "build.log",
    )
    if build["timed_out"] or build["exit_code"] != 0:
        raise RuntimeError("wheel/sdist build failed")
    artifacts = sorted([*dist.glob("*.whl"), *dist.glob("*.tar.gz")])
    if len([path for path in artifacts if path.suffix == ".whl"]) != 1:
        raise RuntimeError("package build did not produce exactly one wheel")
    if len([path for path in artifacts if path.name.endswith(".tar.gz")]) != 1:
        raise RuntimeError("package build did not produce exactly one sdist")

    # Keep ensurepip's bundled setuptools out of both installation targets.
    # The build caller may itself be a pip-free environment.
    installer = run_root / "venv-installer"
    venv.EnvBuilder(with_pip=True, system_site_packages=False).create(installer)
    artifact_results = []
    smoke_script = source_root / "scripts" / "installed_distribution_smoke.py"
    for artifact in artifacts:
        kind = "wheel" if artifact.suffix == ".whl" else "sdist"
        inspection = inspect_distribution(artifact)
        environment = run_root / f"venv-{kind}"
        venv.EnvBuilder(
            with_pip=False, clear=False, system_site_packages=False
        ).create(environment)
        python = environment_python(environment)
        dependency_path_file = environment_site_packages(environment) / (
            "cadclaw-approved-dependencies.pth"
        )
        dependency_path_file.write_text(
            os.linesep.join(str(path) for path in dependency_roots) + os.linesep,
            encoding="utf-8",
        )
        install = run_bounded(
            [
                str(environment_python(installer)),
                "-m",
                "pip",
                "--python",
                str(python),
                "install",
                "--disable-pip-version-check",
                "--no-deps",
                "--no-build-isolation",
                "--force-reinstall",
                str(artifact),
            ],
            cwd=run_root,
            env=env,
            timeout_seconds=900,
            log_path=run_root / f"install-{kind}.log",
        )
        if install["timed_out"] or install["exit_code"] != 0:
            raise RuntimeError(f"{kind} installation failed")
        smoke_output = run_root / f"smoke-{kind}.json"
        smoke_run = run_bounded(
            [
                str(python),
                str(smoke_script),
                "--source-root",
                str(source_root),
                "--output",
                str(smoke_output),
            ],
            cwd=run_root,
            env=env,
            timeout_seconds=180,
            log_path=run_root / f"smoke-{kind}.log",
        )
        if smoke_run["timed_out"] or smoke_run["exit_code"] != 0:
            raise RuntimeError(f"{kind} installed smoke failed")
        smoke = json.loads(smoke_output.read_text(encoding="utf-8"))
        if smoke.get("accepted") is not True:
            raise RuntimeError(f"{kind} installed smoke was not accepted")
        artifact_results.append(
            {
                "kind": kind,
                "inspection": inspection,
                "install": install,
                "smoke_run": smoke_run,
                "smoke": smoke,
            }
        )

    final_commit = subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(source_root), "rev-parse", "HEAD"],
        text=True,
        timeout=30,
    ).strip()
    final_status = subprocess.check_output(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(source_root),
            "status",
            "--porcelain",
            "--untracked-files=no",
        ],
        text=True,
        timeout=30,
    ).strip()
    if final_commit != commit or final_status:
        raise RuntimeError("package validation changed the source checkout")

    return {
        "schema": "cadclaw.distribution_validation.v2",
        "accepted": True,
        "commit": commit,
        "source_checkout_unchanged_by_build": True,
        "child_environment": environment_policy.attestation(),
        "approved_dependency_roots": len(dependency_roots),
        "build": build,
        "artifacts": artifact_results,
        "run_directory": run_root.name,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    arguments = parser.parse_args(argv)
    attempt_root = (
        arguments.output_root.resolve() / f"attempt-{time.time_ns()}"
    )
    attempt_root.mkdir(parents=True)
    try:
        summary = build_and_validate(arguments.source_root, attempt_root)
    except BaseException as exc:
        summary = {
            "schema": "cadclaw.distribution_validation.v2",
            "accepted": False,
            "error": {"type": type(exc).__name__, "details_retained": False},
        }
    finally:
        for run_root in attempt_root.glob("run-*"):
            for name in ("child-temp", "source", "source.tar"):
                path = run_root / name
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
            for environment in run_root.glob("venv-*"):
                shutil.rmtree(environment, ignore_errors=True)
    summary_path = attempt_root / "SUMMARY.json"
    summary_path.write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps({"accepted": summary["accepted"], "summary": str(summary_path)}))
    return 0 if summary["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
