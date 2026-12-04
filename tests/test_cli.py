from content_intelligence.cli import main


def test_init_and_doctor_json(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    assert main(["init", "--config", str(config)]) == 0
    assert main(["doctor", "--config", str(config), "--json"]) == 0
    output = capsys.readouterr().out
    assert '"ok": true' in output
    assert '"yt_dlp": {"enabled": false, "status": "disabled"}' in output


def test_init_does_not_overwrite(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("keep", encoding="utf-8")
    assert main(["init", "--config", str(config)]) == 2
    assert config.read_text(encoding="utf-8") == "keep"
