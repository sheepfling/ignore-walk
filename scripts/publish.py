"""Release checks and distribution builds for PyPI publication."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from collections.abc import Sequence
from email.parser import BytesParser
from pathlib import Path
from typing import Final

PACKAGE_NAME: Final = "ignore-walk"
PYPI_JSON_URL: Final = "https://pypi.org/pypi/{name}/{version}/json"
TAG_PATTERN: Final = re.compile(r"^v(\d+\.\d+\.\d+)$")
USER_AGENT: Final = "ignore-walk-publish-check"


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def fail(message: str) -> int:
    print(f"FAILED: {message}", file=sys.stderr, flush=True)
    return 1


def succeed(message: str) -> int:
    print(f"PASSED: {message}", flush=True)
    return 0


def version_from_tag(tag: str) -> str:
    match = TAG_PATTERN.fullmatch(tag)
    if match is None:
        raise ValueError(f"release tag must look like vX.Y.Z, got {tag!r}")
    return match.group(1)


def tag_from_ref(ref: str) -> str:
    prefix = "refs/tags/"
    if not ref.startswith(prefix):
        raise ValueError(f"release ref must be a tag, got {ref!r}")
    return ref.removeprefix(prefix)


def _run_git(arguments: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def check_tag(ref: str) -> int:
    try:
        tag = tag_from_ref(ref) if ref.startswith("refs/") else ref
        version = version_from_tag(tag)
    except ValueError as error:
        return fail(str(error))
    print(f"Release tag {tag} maps to version {version}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"version={version}\n")
            handle.write(f"tag={tag}\n")
    return succeed(f"release tag {tag}")


def check_main(commit: str, main_ref: str, *, cwd: Path | None = None) -> int:
    root = project_root() if cwd is None else cwd
    resolved = _run_git(["rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=root)
    if resolved.returncode:
        detail = resolved.stderr.strip() or f"could not resolve commit {commit}"
        return fail(detail)
    commit_sha = resolved.stdout.strip()

    main = _run_git(["rev-parse", "--verify", f"{main_ref}^{{commit}}"], cwd=root)
    if main.returncode:
        return fail(
            f"main ref {main_ref} is missing; fetch origin/main before checking "
            "whether the release commit is on main"
        )

    ancestor = _run_git(["merge-base", "--is-ancestor", commit_sha, main_ref], cwd=root)
    if ancestor.returncode:
        return fail(
            f"commit {commit_sha} is not contained in {main_ref}; "
            "refusing to publish a revision that is not on main"
        )
    return succeed(f"commit {commit_sha} is on {main_ref}")


def _pypi_request(version: str) -> urllib.request.Request:
    url = PYPI_JSON_URL.format(name=PACKAGE_NAME, version=version)
    return urllib.request.Request(url, headers={"User-Agent": USER_AGENT})


def published_filenames(version: str) -> list[str] | None:
    """Return PyPI filenames for this version, or None when the version is absent."""
    try:
        with urllib.request.urlopen(_pypi_request(version), timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise RuntimeError(
            f"could not confirm whether {PACKAGE_NAME} {version} is already on PyPI "
            f"(HTTP {error.code})"
        ) from error
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as error:
        raise RuntimeError(
            f"could not confirm whether {PACKAGE_NAME} {version} is already on PyPI ({error})"
        ) from error

    urls = payload.get("urls")
    if not isinstance(urls, list):
        raise RuntimeError(
            f"PyPI returned an unexpected response for {PACKAGE_NAME} {version}; refusing to upload"
        )
    filenames = [
        item["filename"]
        for item in urls
        if isinstance(item, dict) and isinstance(item.get("filename"), str)
    ]
    return filenames


def check_pypi(version: str) -> int:
    try:
        filenames = published_filenames(version)
    except RuntimeError as error:
        return fail(str(error))
    if filenames is None:
        return succeed(f"{PACKAGE_NAME} {version} is not on PyPI")
    listed = ", ".join(filenames) if filenames else "no files listed"
    return fail(
        f"{PACKAGE_NAME} {version} is already on PyPI ({listed}). "
        "Refusing to upload, overwrite, or skip this version. "
        "PyPI does not allow replacing files, and a partial upload would leave "
        "the release inconsistent. If this version was published by hand, do not "
        "re-run the upload for the same tag."
    )


def _metadata_from_message(raw: bytes, source: str) -> tuple[str, str]:
    message = BytesParser().parsebytes(raw)
    name = message.get("Name")
    version = message.get("Version")
    if not name or not version:
        raise ValueError(f"{source} is missing Name or Version metadata")
    return name, version


def wheel_metadata(path: Path) -> tuple[str, str]:
    with zipfile.ZipFile(path) as archive:
        metadata_names = [
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(metadata_names) != 1:
            raise ValueError(f"{path.name} does not contain exactly one METADATA file")
        return _metadata_from_message(archive.read(metadata_names[0]), path.name)


def sdist_metadata(path: Path) -> tuple[str, str]:
    with tarfile.open(path, "r:gz") as archive:
        members = [
            member
            for member in archive.getmembers()
            if member.isfile() and member.name.endswith("/PKG-INFO")
        ]
        top_level = [member for member in members if member.name.count("/") == 1]
        chosen = top_level or members
        if len(chosen) != 1:
            raise ValueError(f"{path.name} does not contain exactly one PKG-INFO file")
        extracted = archive.extractfile(chosen[0])
        if extracted is None:
            raise ValueError(f"could not read PKG-INFO from {path.name}")
        return _metadata_from_message(extracted.read(), path.name)


def distribution_files(dist_dir: Path) -> tuple[Path, Path]:
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    extras = sorted(
        path
        for path in dist_dir.iterdir()
        if path.is_file()
        and path.name != "SHA256SUMS"
        and path.suffix != ".whl"
        and not path.name.endswith(".tar.gz")
    )
    if extras:
        names = ", ".join(path.name for path in extras)
        raise ValueError(f"unexpected files in {dist_dir}: {names}")
    if len(wheels) != 1 or len(sdists) != 1:
        found = ", ".join(path.name for path in [*wheels, *sdists]) or "none"
        raise ValueError(f"expected one wheel and one source archive, found {found}")
    return wheels[0], sdists[0]


def check_distributions(dist_dir: Path, expected_version: str | None) -> int:
    try:
        wheel, sdist = distribution_files(dist_dir)
        wheel_name, wheel_version = wheel_metadata(wheel)
        sdist_name, sdist_version = sdist_metadata(sdist)
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        return fail(str(error))

    problems: list[str] = []
    if wheel_name != PACKAGE_NAME:
        problems.append(f"{wheel.name} has name {wheel_name!r}")
    if sdist_name != PACKAGE_NAME:
        problems.append(f"{sdist.name} has name {sdist_name!r}")
    if wheel_version != sdist_version:
        problems.append(
            f"wheel version {wheel_version!r} does not match source archive "
            f"version {sdist_version!r}"
        )
    if expected_version is not None:
        if wheel_version != expected_version:
            problems.append(
                f"{wheel.name} reports version {wheel_version!r}, expected {expected_version!r}"
            )
        if sdist_version != expected_version:
            problems.append(
                f"{sdist.name} reports version {sdist_version!r}, expected {expected_version!r}"
            )
        expected_wheel_prefix = f"ignore_walk-{expected_version}-"
        expected_sdist = f"ignore_walk-{expected_version}.tar.gz"
        if not wheel.name.startswith(expected_wheel_prefix):
            problems.append(
                f"wheel filename {wheel.name!r} does not start with {expected_wheel_prefix!r}"
            )
        if sdist.name != expected_sdist:
            problems.append(
                f"source archive filename {sdist.name!r} does not match {expected_sdist!r}"
            )
    if problems:
        return fail("; ".join(problems))

    version = expected_version or wheel_version
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"version={version}\n")
    return succeed(f"{wheel.name} and {sdist.name} are {PACKAGE_NAME} {version}")


def write_hashes(dist_dir: Path) -> int:
    try:
        wheel, sdist = distribution_files(dist_dir)
    except (OSError, ValueError) as error:
        return fail(str(error))
    lines = []
    for path in (wheel, sdist):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.name}")
        print(f"{digest}  {path.name}")
    (dist_dir / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return succeed("wrote SHA256SUMS")


def check_hashes(dist_dir: Path) -> int:
    sums = dist_dir / "SHA256SUMS"
    if not sums.is_file():
        return fail(f"{sums} is missing")
    expected: dict[str, str] = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        if not digest or not name:
            return fail(f"invalid SHA256SUMS line: {line!r}")
        expected[name] = digest
    try:
        wheel, sdist = distribution_files(dist_dir)
    except (OSError, ValueError) as error:
        return fail(str(error))
    problems: list[str] = []
    for path in (wheel, sdist):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        recorded = expected.get(path.name)
        if recorded is None:
            problems.append(f"{path.name} is missing from SHA256SUMS")
        elif recorded != digest:
            problems.append(f"{path.name} hash {digest} does not match SHA256SUMS {recorded}")
    if problems:
        return fail("; ".join(problems))
    return succeed("distribution hashes match SHA256SUMS")


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _venv_script(venv_dir: Path, name: str) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def smoke_wheel(dist_dir: Path, expected_version: str) -> int:
    try:
        wheel, _sdist = distribution_files(dist_dir)
    except (OSError, ValueError) as error:
        return fail(str(error))

    with tempfile.TemporaryDirectory(prefix="ignore-walk-smoke-") as temporary:
        root = Path(temporary)
        venv_dir = root / "venv"
        created = subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            check=False,
        )
        if created.returncode:
            return fail("could not create a clean virtual environment for the wheel smoke test")
        python = _venv_python(venv_dir)
        install = subprocess.run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check", str(wheel)],
            check=False,
        )
        if install.returncode:
            return fail(f"could not install {wheel.name} in a clean environment")

        commands = [
            [
                str(python),
                "-c",
                "from importlib.metadata import version; print(version('ignore-walk'))",
            ],
            [str(_venv_script(venv_dir, "igw")), "--version"],
            [str(_venv_script(venv_dir, "ignore-walk")), "--version"],
            [str(python), "-m", "ignore_walk", "--version"],
        ]
        for command in commands:
            result = subprocess.run(
                command,
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            reported = result.stdout.strip()
            if result.returncode or reported != expected_version:
                detail = reported or result.stderr.strip() or f"exit {result.returncode}"
                return fail(
                    f"installed wheel reported {detail!r}, expected version {expected_version}"
                )
            print(reported)
    return succeed(f"installed wheel reports version {expected_version}")


def build_distributions(outdir: Path, expected_version: str | None) -> int:
    if outdir.exists() and any(outdir.iterdir()):
        return fail(f"output directory {outdir} is not empty")
    outdir.mkdir(parents=True, exist_ok=True)
    print("\n==> Build wheel and source archive", flush=True)
    built = subprocess.run(
        [sys.executable, "-m", "build", "--outdir", str(outdir)],
        cwd=project_root(),
        check=False,
    )
    if built.returncode:
        return fail("building the wheel and source archive failed")

    result = check_distributions(outdir, expected_version)
    if result:
        return result
    version = expected_version
    if version is None:
        _wheel, sdist = distribution_files(outdir)
        _name, version = sdist_metadata(sdist)

    print("\n==> Twine metadata validation", flush=True)
    artifacts = [str(path) for path in distribution_files(outdir)]
    twine = subprocess.run(
        [sys.executable, "-m", "twine", "check", "--strict", *artifacts],
        cwd=project_root(),
        check=False,
    )
    if twine.returncode:
        return fail("twine check --strict failed")

    smoke = smoke_wheel(outdir, version)
    if smoke:
        return smoke
    return write_hashes(outdir)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    tag_command = commands.add_parser("check-tag", help="require a vX.Y.Z release tag")
    tag_command.add_argument("--ref", required=True, help="tag name or refs/tags/vX.Y.Z")

    main_command = commands.add_parser(
        "check-main", help="require the release commit to be contained in main"
    )
    main_command.add_argument("--commit", default="HEAD")
    main_command.add_argument("--main-ref", default="origin/main")

    pypi_command = commands.add_parser(
        "check-pypi", help="fail if this version is already present on PyPI"
    )
    pypi_command.add_argument("--version")
    pypi_command.add_argument("--dist-dir", type=Path)

    dist_command = commands.add_parser(
        "check-dist", help="require matching ignore-walk distributions"
    )
    dist_command.add_argument("--dist-dir", type=Path, required=True)
    dist_command.add_argument("--expected-version")

    hash_command = commands.add_parser(
        "check-hashes", help="verify SHA256SUMS for the distributions"
    )
    hash_command.add_argument("--dist-dir", type=Path, required=True)

    smoke_command = commands.add_parser(
        "smoke", help="install the wheel in a clean environment and check its version"
    )
    smoke_command.add_argument("--dist-dir", type=Path, required=True)
    smoke_command.add_argument("--expected-version", required=True)

    build_command = commands.add_parser(
        "build", help="build, check, and hash the wheel and source archive"
    )
    build_command.add_argument("--outdir", type=Path, required=True)
    build_command.add_argument("--expected-version")

    arguments = parser.parse_args(argv)
    if arguments.command == "check-tag":
        return check_tag(arguments.ref)
    if arguments.command == "check-main":
        return check_main(arguments.commit, arguments.main_ref)
    if arguments.command == "check-pypi":
        version = arguments.version
        if version is None:
            if arguments.dist_dir is None:
                return fail("check-pypi requires --version or --dist-dir")
            try:
                _wheel, sdist = distribution_files(arguments.dist_dir)
                _name, version = sdist_metadata(sdist)
            except (OSError, ValueError, tarfile.TarError) as error:
                return fail(str(error))
        return check_pypi(version)
    if arguments.command == "check-dist":
        return check_distributions(arguments.dist_dir, arguments.expected_version)
    if arguments.command == "check-hashes":
        return check_hashes(arguments.dist_dir)
    if arguments.command == "smoke":
        return smoke_wheel(arguments.dist_dir, arguments.expected_version)
    return build_distributions(arguments.outdir, arguments.expected_version)


if __name__ == "__main__":
    raise SystemExit(main())
