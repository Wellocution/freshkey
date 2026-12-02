# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey init` writes the `examples/env-files` installation, which the offline check passes as it stands."""

import json
from pathlib import Path

from freshkey import cli

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "env-files"


def test_init_writes_the_env_files_example_once_and_check_passes_on_it(tmp_path, chosen_config, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init"]) == 0
    for name in ("freshkey.yaml", "registry.yaml"):
        assert (tmp_path / name).read_text() == (EXAMPLE / name).read_text()
    assert (tmp_path / "secrets" / "prod" / "billing.env").stat().st_mode & 0o777 == 0o600
    assert cli.main(["check", "--strict", "--config", str(tmp_path / "freshkey.yaml")]) == 0

    capsys.readouterr()
    assert cli.main(["init", "--json"]) == 1
    assert "nothing written" in json.loads(capsys.readouterr().out)["error"]


def test_selftest_on_a_store_that_cannot_make_throwaway_secrets_is_a_usage_error(tmp_path, chosen_config, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cli.main(["init"])
    capsys.readouterr()
    assert cli.main(["selftest", "--store", "env-files", "--yes", "--config", str(tmp_path / "freshkey.yaml"), "--json"]) == 2
    assert "not supported for store env-files" in json.loads(capsys.readouterr().out)["error"]
