"""The whole flow on the fixture data, through __main__'s argument parsing: prepare, personas, run (development and
sealed), report. Fake Zep and persona maker, fake model; nothing here calls a model, Zep or the network."""

import json
from pathlib import Path

import pytest

from bench.twin2k import __main__ as cli
from bench.twin2k import runner

from .test_crowd import make_services
from .test_runner import FakeLLM

FIXTURE = Path(__file__).parent / "fixtures" / "twin2k"
MODEL = {"base_url": "http://fake.invalid/v1", "model": "fake-model", "key_env": "FAKE_KEY_ENV",
         "price_in": None, "price_out": None}


@pytest.fixture
def world(tmp_path, monkeypatch):
    setups = tmp_path / "setups.json"
    setups.write_text(json.dumps({"fake": {"persona": MODEL, "twitter": MODEL, "reddit": MODEL, "concurrency": 2}}))
    sealed = tmp_path / "sealed.json"
    sealed.write_text(json.dumps(["loop07"]))  # the fixture has 3 products; keep two for development
    data_dir = tmp_path / "data"
    fake = FakeLLM()
    services, _ = make_services()
    monkeypatch.setattr(cli, "SETUPS_PATH", setups)
    monkeypatch.setattr(cli, "SEALED_PATH", sealed)
    monkeypatch.setattr(cli, "CROWD_DIR", data_dir)
    monkeypatch.setattr(cli, "crowd_services", lambda: services)
    monkeypatch.setattr(runner, "_default_client", fake)
    return data_dir, sealed, fake


def go(*argv) -> int:
    return cli.main([str(a) for a in argv])


def test_full_flow(world, capsys):
    data_dir, sealed, fake = world
    prepared, runs, reports = data_dir / "prepared", data_dir / "runs", data_dir / "reports"
    common = ["--prepared-dir", prepared, "--run-dir", runs]

    assert go("prepare", "--data-dir", FIXTURE, "--out-dir", prepared) == 0
    assert json.loads(sealed.read_text()) == ["loop07"]  # untouched
    ids = {}
    assert go("personas", "--setup", "fake", "--n", 6) == 0
    assert len(list(data_dir.glob("personas-*.jsonl"))) == 1
    capsys.readouterr()

    def run_cmd(condition, *extra):
        assert go("run", "--condition", condition, "--setup", "fake", "--yes", *common, *extra) == 0
        out = capsys.readouterr().out
        return next(x.split(": ", 1)[1] for x in out.splitlines() if x.startswith("Run ID: "))

    for condition in ("crowd", "faceless", "direct"):
        ids[condition] = run_cmd(condition)
    for condition in ("crowd", "direct"):
        ids[condition + "-sealed"] = run_cmd(condition, "--sealed")
    assert len(fake.requests) > 0

    # A second run asks nothing and a second sealed run is refused.
    before = len(fake.requests)
    run_cmd("crowd")
    assert len(fake.requests) == before
    assert go("run", "--condition", "crowd", "--setup", "fake", "--yes", "--sealed", *common) == 1
    capsys.readouterr()

    assert go("report", "--run-dir", runs, "--prepared-dir", prepared, "--crowd-dir", data_dir,
              "--out-dir", reports) == 0
    path = Path(next(x for x in capsys.readouterr().out.splitlines() if x.startswith("Report: "))[len("Report: "):])
    text = path.read_text()
    assert "## Verdict" in text
    assert "No verdict" not in text
    assert "Toubia" in text
