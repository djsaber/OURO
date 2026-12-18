from __future__ import annotations

import shutil
import subprocess
import tarfile
import zipfile

import pytest

from ouro.adapters.plugins.sources import (
    ArchivePluginSource,
    GitPluginSource,
    LocalPluginSource,
    PackageLimits,
    PluginSourceMaterializer,
    source_provider,
)
from ouro.kernel.errors import PluginPackageError


def _git(repository, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
    )


def _create_repository(root) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is unavailable")
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "tests@example.invalid")
    _git(root, "config", "user.name", "OURO tests")
    plugin = root / "plugins" / "example"
    plugin.mkdir(parents=True)
    (plugin / "plugin.py").write_text(
        "from ouro.sdk.plugins import PluginRegistration\n"
        "def register(context):\n    return PluginRegistration()\n",
        encoding="utf-8",
    )
    (root / "outside.bin").write_bytes(b"x" * 8192)
    _git(root, "add", ".")
    _git(root, "commit", "-m", "fixture")


def test_git_subdirectory_is_size_checked_before_sparse_checkout(tmp_path) -> None:
    repository = tmp_path / "repository"
    _create_repository(repository)
    destination = tmp_path / "materialized"
    destination.mkdir()
    source = GitPluginSource(
        repository.as_uri(),
        subdirectory="plugins/example",
        limits=PackageLimits(max_files=10, max_file_bytes=4096, max_total_bytes=8192),
    )

    materialized = source.materialize(destination)

    assert (materialized.root / "plugin.py").is_file()
    assert not (destination / "repository" / "outside.bin").exists()


@pytest.mark.parametrize("archive_type", ["zip", "tar"])
def test_archive_materialization_excludes_cache_payload_and_limits(tmp_path, archive_type):
    source = tmp_path / "source"
    source.mkdir()
    (source / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    cache = source / "__pycache__" / "module.pyc"
    cache.parent.mkdir()
    cache.write_bytes(b"cached" * 2000)
    archive_path = tmp_path / f"source.{archive_type}"
    if archive_type == "zip":
        with zipfile.ZipFile(archive_path, "w") as archive:
            for path in source.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(source).as_posix())
    else:
        with tarfile.open(archive_path, "w") as archive:
            for path in source.rglob("*"):
                if path.is_file():
                    archive.add(path, arcname=path.relative_to(source).as_posix())
    destination = tmp_path / "materialized"
    destination.mkdir()

    materialized = ArchivePluginSource(
        archive_path, limits=PackageLimits(max_files=1, max_file_bytes=100, max_total_bytes=100)
    ).materialize(destination)

    assert (materialized.root / "module.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (materialized.root / "__pycache__").exists()


def test_git_source_excludes_cache_payload_from_package_limits(tmp_path):
    repository = tmp_path / "repository"
    _create_repository(repository)
    cache = repository / "plugins" / "example" / "__pycache__" / "module.pyc"
    cache.parent.mkdir()
    cache.write_bytes(b"cached" * 2000)
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "cache")
    destination = tmp_path / "materialized"
    destination.mkdir()

    materialized = GitPluginSource(
        repository.as_uri(),
        subdirectory="plugins/example",
        limits=PackageLimits(max_files=1, max_file_bytes=4096, max_total_bytes=8192),
    ).materialize(destination)

    assert (materialized.root / "plugin.py").is_file()
    assert not (materialized.root / "__pycache__").exists()


def test_git_oversized_plugin_blob_is_rejected_before_checkout(tmp_path) -> None:
    repository = tmp_path / "repository"
    _create_repository(repository)
    oversized = repository / "plugins" / "example" / "oversized.bin"
    oversized.write_bytes(b"x" * 8192)
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "oversized")
    destination = tmp_path / "materialized"
    destination.mkdir()
    source = GitPluginSource(
        repository.as_uri(),
        subdirectory="plugins/example",
        limits=PackageLimits(max_files=10, max_file_bytes=4096, max_total_bytes=16384),
    )

    with pytest.raises(PluginPackageError, match="exceeds size limit"):
        source.materialize(destination)

    assert not (destination / "repository" / "plugins" / "example" / "oversized.bin").exists()


@pytest.mark.parametrize("kind", ["zip", "tar"])
@pytest.mark.parametrize(
    "limit, failure",
    [
        (PackageLimits(), None),
        (PackageLimits(max_files=2), "file count"),
        (PackageLimits(max_file_bytes=6), "member exceeds size"),
        (PackageLimits(max_total_bytes=10), "total size"),
    ],
)
def test_packaged_plugin_root_is_scoped_and_bounded(tmp_path, kind, limit, failure):
    package = tmp_path / "calendar"
    package.mkdir()
    (package / "plugin.py").write_bytes(b"VALUE = 1")
    (package / "notes.txt").write_bytes(b"note")
    path = tmp_path / f"calendar.{kind}"
    if kind == "zip":
        with zipfile.ZipFile(path, "w") as archive:
            archive.mkdir("calendar/")
            for file in package.iterdir():
                archive.write(file, "calendar/" + file.name)
    else:
        with tarfile.open(path, "w") as tar:
            tar.add(package, arcname="calendar")
    source = ArchivePluginSource(path, limits=limit)
    if failure:
        with pytest.raises(PluginPackageError, match=failure), PluginSourceMaterializer(source):
            pytest.fail("invalid archive was accepted")
    else:
        with PluginSourceMaterializer(source_provider(path)) as prepared:
            assert prepared.root.name == "calendar"
            assert (prepared.root / "plugin.py").read_bytes() == b"VALUE = 1"
        assert not prepared.root.exists()


@pytest.mark.parametrize("name", ["CONIN$", "LPT¹.txt", "NUL .txt", "file?.py", "C:plugin.py"])
def test_nonportable_plugin_member_rejected_before_extraction(tmp_path, name):
    path = tmp_path / "plugin.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("plugin.py", "")
        archive.writestr(f"assets/{name}", "")

    with pytest.raises(PluginPackageError, match="not portable"):
        ArchivePluginSource(path).materialize(tmp_path)
    assert not (tmp_path / "package" / "plugin.py").exists()


@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_archive_link_is_rejected_before_loading_plugin(tmp_path, kind):
    path = tmp_path / f"plugin.{kind}"
    if kind == "zip":
        entry = zipfile.ZipInfo("plugin.py")
        entry.external_attr = 0o120777 << 16
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(entry, "other.py")
    else:
        link = tarfile.TarInfo("plugin.py")
        link.type = tarfile.SYMTYPE
        link.linkname = "other.py"
        with tarfile.open(path, "w") as tar:
            tar.addfile(link)
    with pytest.raises(PluginPackageError, match="unsafe entry|symlink"):
        ArchivePluginSource(path).materialize(tmp_path)


def test_source_selection_preserves_git_ref_and_rejects_missing_or_invalid_inputs(tmp_path):
    assert source_provider(tmp_path) == LocalPluginSource(tmp_path)
    url = "https://example.org/plugins.git"
    assert source_provider("git+" + url, ref="stable", subdirectory="review") == GitPluginSource(
        url, ref="stable", subdirectory="review"
    )
    absent = tmp_path / "absent"
    with pytest.raises(PluginPackageError, match="does not exist"):
        source_provider(absent)
    with pytest.raises(PluginPackageError, match="not a directory"):
        LocalPluginSource(absent).materialize(tmp_path)
    with pytest.raises(PluginPackageError, match="does not exist"):
        ArchivePluginSource(absent).materialize(tmp_path)
    absent.write_text("plain text", encoding="utf-8")
    with pytest.raises(PluginPackageError, match="unsupported plugin archive"):
        source_provider(absent).materialize(tmp_path)


@pytest.mark.parametrize(
    "subdirectory,limits,reason",
    [
        ("unknown", PackageLimits(), "contains no files"),
        (None, PackageLimits(max_files=1), "file count"),
        (None, PackageLimits(max_total_bytes=8192), "total size"),
    ],
)
def test_git_source_checks_the_selected_tree_before_publication(
    tmp_path, subdirectory, limits, reason
):
    repository = tmp_path / "repo"
    _create_repository(repository)
    source = GitPluginSource(repository.as_uri(), subdirectory=subdirectory, limits=limits)
    with pytest.raises(PluginPackageError, match=reason):
        source.materialize(tmp_path / "extraction")
    assert not (tmp_path / "extraction" / "package").exists()
