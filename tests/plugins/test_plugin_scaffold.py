import json

import pytest

from ouro.cli.main import main


@pytest.mark.parametrize("destination_exists", [False, True])
def test_scaffold_failure_preserves_existing_content_and_leaves_no_candidate(
    tmp_path, capsys, destination_exists
):
    destination = tmp_path / "plugin"
    if destination_exists:
        destination.mkdir()
        (destination / "keep.txt").write_text("user content", encoding="utf-8")
    owner = "dev.example" if destination_exists else "not portable"
    assert (
        main(
            [
                "plugin",
                "scaffold",
                str(destination),
                "--plugin-id",
                owner,
                "--name",
                "Test",
                "--json",
                "--home",
                str(tmp_path / "home"),
            ]
        )
        != 0
    )
    output = json.loads(capsys.readouterr().out)
    assert "already exists" in str(output) if destination_exists else "plugin_id" in str(output)
    if destination_exists:
        assert (destination / "keep.txt").read_text(encoding="utf-8") == "user content"
    else:
        assert not destination.exists()
    assert not [p for p in tmp_path.iterdir() if p.name not in {"plugin", "home"}]
