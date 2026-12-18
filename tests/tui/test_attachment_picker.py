import pytest

from ouro.tui.workspace.composer.attachment_picker import AttachmentEntry, AttachmentPicker


def test_directory_scan_sorts_directories_before_files(tmp_path):
    (tmp_path / "z-dir").mkdir()
    (tmp_path / "A-dir").mkdir()
    (tmp_path / "b.txt").touch()
    (tmp_path / "a.txt").touch()
    entries = AttachmentPicker.read_directory(tmp_path)
    assert entries == tuple(
        AttachmentEntry(tmp_path / name, directory)
        for name, directory in (
            ("A-dir", True),
            ("z-dir", True),
            ("a.txt", False),
            ("b.txt", False),
        )
    )


def test_directory_scan_excludes_symbolic_links(tmp_path, make_symlink):
    target = tmp_path / "directory"
    target.mkdir()
    file = tmp_path / "file.txt"
    file.touch()
    make_symlink(tmp_path / "directory-link", target, directory=True)
    make_symlink(tmp_path / "file-link", file)
    make_symlink(tmp_path / "broken-link", tmp_path / "missing")
    assert AttachmentPicker.read_directory(tmp_path) == (
        AttachmentEntry(target, True),
        AttachmentEntry(file, False),
    )


def test_directory_scan_returns_empty_or_reports_missing_directory(tmp_path):
    assert AttachmentPicker.read_directory(tmp_path) == ()
    with pytest.raises(FileNotFoundError):
        AttachmentPicker.read_directory(tmp_path / "missing")
