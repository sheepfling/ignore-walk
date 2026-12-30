"""Release-gate checks used by the PyPI publication workflow."""

from __future__ import annotations

import io
import json
import tarfile
import urllib.error
import zipfile
from email.message import EmailMessage
from pathlib import Path

import pytest

from scripts import publish


def _metadata(name: str, version: str) -> bytes:
    message = EmailMessage()
    message["Metadata-Version"] = "2.1"
    message["Name"] = name
    message["Version"] = version
    return message.as_bytes()


def write_wheel(path: Path, *, name: str = "ignore-walk", version: str = "0.0.4") -> None:
    dist_info = f"ignore_walk-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{dist_info}/METADATA", _metadata(name, version))
        archive.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\n")


def write_sdist(path: Path, *, name: str = "ignore-walk", version: str = "0.0.4") -> None:
    payload = _metadata(name, version)
    info = tarfile.TarInfo(name=f"ignore_walk-{version}/PKG-INFO")
    info.size = len(payload)
    with tarfile.open(path, "w:gz") as archive:
        archive.addfile(info, io.BytesIO(payload))


def test_release_tags_map_to_versions() -> None:
    assert publish.version_from_tag("v0.0.4") == "0.0.4"
    assert publish.tag_from_ref("refs/tags/v1.2.3") == "v1.2.3"


@pytest.mark.parametrize("tag", ["0.0.4", "v0.0", "v0.0.4rc1", "release-0.0.4"])
def test_invalid_release_tags_are_rejected(tag: str) -> None:
    with pytest.raises(ValueError, match=r"vX\.Y\.Z"):
        publish.version_from_tag(tag)


def test_check_tag_writes_github_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert publish.check_tag("refs/tags/v0.0.4") == 0
    written = output.read_text(encoding="utf-8")
    assert "version=0.0.4" in written
    assert "tag=v0.0.4" in written


def test_matching_distributions_are_accepted(tmp_path: Path) -> None:
    write_wheel(tmp_path / "ignore_walk-0.0.4-py3-none-any.whl")
    write_sdist(tmp_path / "ignore_walk-0.0.4.tar.gz")
    assert publish.check_distributions(tmp_path, "0.0.4") == 0


def test_tag_version_must_match_both_distributions(tmp_path: Path) -> None:
    write_wheel(tmp_path / "ignore_walk-0.0.4-py3-none-any.whl", version="0.0.4")
    write_sdist(tmp_path / "ignore_walk-0.0.5.tar.gz", version="0.0.5")
    assert publish.check_distributions(tmp_path, "0.0.4") == 1


def test_hashes_round_trip(tmp_path: Path) -> None:
    write_wheel(tmp_path / "ignore_walk-0.0.4-py3-none-any.whl")
    write_sdist(tmp_path / "ignore_walk-0.0.4.tar.gz")
    assert publish.write_hashes(tmp_path) == 0
    assert publish.check_hashes(tmp_path) == 0
    (tmp_path / "ignore_walk-0.0.4.tar.gz").write_bytes(b"changed")
    assert publish.check_hashes(tmp_path) == 1


class _FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_unpublished_versions_are_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(request: object, timeout: int = 30) -> None:
        raise urllib.error.HTTPError(
            "https://pypi.org/pypi/ignore-walk/0.0.4/json",
            404,
            "Not Found",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,
        )

    monkeypatch.setattr(publish.urllib.request, "urlopen", missing)
    assert publish.check_pypi("0.0.4") == 0


def test_published_versions_fail_with_filenames(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "urls": [
            {"filename": "ignore_walk-0.0.3-py3-none-any.whl"},
        ]
    }
    monkeypatch.setattr(
        publish.urllib.request,
        "urlopen",
        lambda request, timeout=30: _FakeResponse(payload),
    )
    assert publish.check_pypi("0.0.3") == 1


def test_commit_must_be_on_main(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    publish._run_git(["init"], cwd=repo)
    publish._run_git(["config", "user.email", "tests@example.invalid"], cwd=repo)
    publish._run_git(["config", "user.name", "Release Tests"], cwd=repo)
    (repo / "README").write_text("main\n", encoding="utf-8")
    publish._run_git(["add", "README"], cwd=repo)
    publish._run_git(["commit", "-m", "main"], cwd=repo)
    publish._run_git(["branch", "-M", "main"], cwd=repo)
    main_sha = publish._run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    assert publish.check_main(main_sha, "main", cwd=repo) == 0

    publish._run_git(["checkout", "-b", "topic"], cwd=repo)
    (repo / "README").write_text("topic\n", encoding="utf-8")
    publish._run_git(["add", "README"], cwd=repo)
    publish._run_git(["commit", "-m", "topic"], cwd=repo)
    topic_sha = publish._run_git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    assert publish.check_main(topic_sha, "main", cwd=repo) == 1


def test_pypi_lookup_errors_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(request: object, timeout: int = 30) -> None:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(publish.urllib.request, "urlopen", broken)
    assert publish.check_pypi("0.0.4") == 1
