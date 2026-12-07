from __future__ import annotations

import json

from ouro.cli.main import main
from ouro.skills import default_skill_roots


def test_skill_source_config_defaults_to_all_host_directories_enabled(tmp_path, capsys) -> None:
    code = main(["config", "skills", "--home", str(tmp_path), "--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["skills"]["domains"] == dict.fromkeys(
        ("agents", "ouro", "codex", "claude"), True
    )
    assert payload["skills"]["granularities"] == {"global": True, "project": True}
    assert all(source["enabled"] for source in payload["skills"]["sources"])


def test_skill_source_config_updates_scoped_ouro_and_host_sources(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "skills",
            "--home",
            str(tmp_path),
            "--disable-domain",
            "ouro",
            "--disable-granularity",
            "project",
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    states = {
        source["source_id"].split("@")[0]: source["enabled"]
        for source in payload["skills"]["sources"]
    }
    assert states["ouro.user"] is False
    assert states["ouro.workspace"] is False
    assert states["codex.user"] is True
    assert states["codex.workspace"] is False

    roots = {root.source_id: root.enabled for root in default_skill_roots(home=tmp_path)}
    assert roots["ouro.user"] is False
    assert roots["codex.workspace"] is False


def test_source_switch_preserves_install_records_even_when_unreadable(tmp_path, capsys):
    config_path = tmp_path / "config" / "config.json"
    config_path.parent.mkdir()
    record = {"source": "collection", "scope": "user", "target": str(tmp_path / "skills" / "a")}
    for installed in ({"review": record}, {"review": record, "unrelated": {}}):
        config_path.write_text(json.dumps({"skills": {"installed": installed}}), encoding="utf-8")
        assert (
            main(
                [
                    "config",
                    "skills",
                    "--home",
                    str(tmp_path),
                    "--disable-domain",
                    "codex",
                    "--json",
                ]
            )
            == 0
        )
        output = capsys.readouterr()
        view = json.loads(output.out)["skills"]
        assert view["domains"]["codex"] is False
        assert "installed" not in view and not output.err
        saved = json.loads(config_path.read_text(encoding="utf-8"))["skills"]
        assert saved["installed"] == installed and saved["disabled_domains"] == ["codex"]


def test_skill_source_config_rejects_conflicting_updates_without_writing(tmp_path, capsys) -> None:
    code = main(
        [
            "config",
            "skills",
            "--home",
            str(tmp_path),
            "--enable-domain",
            "ouro",
            "--disable-domain",
            "ouro",
            "--json",
        ]
    )

    assert code != 0
    payload = json.loads(capsys.readouterr().out)
    assert "cannot be enabled and disabled together" in payload["error"]
    assert not (tmp_path / "config" / "config.json").exists()
