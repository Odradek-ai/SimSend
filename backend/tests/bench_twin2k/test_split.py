"""Product split and prepare (fixture: 3 products, 29 respondents used, 1 skipped)."""

import json
import random
from pathlib import Path

from bench.twin2k import data
from bench.twin2k.__main__ import build_parser
from bench.twin2k.split import load_prepared, prepare, split_products

FIXTURE = Path(__file__).parent / "fixtures" / "twin2k"
IDS = [f"loop{i:02d}" for i in range(1, 41)]


def test_split_is_stable_and_sized():
    dev, sealed = split_products(IDS)
    assert (dev, sealed) == split_products(IDS)
    assert len(sealed) == 12 and len(dev) == 28
    assert sorted(dev + sealed) == IDS


def test_split_independent_of_order():
    shuffled = IDS[:]
    random.Random(1).shuffle(shuffled)
    a, b = split_products(IDS), split_products(shuffled)
    assert (sorted(a[0]), sorted(a[1])) == (sorted(b[0]), sorted(b[1]))


def test_prepare_never_rewrites_sealed_file(tmp_path):
    sealed = tmp_path / "sealed.json"
    sealed.write_bytes(b'["keep",  "me"]\n')
    prepare(FIXTURE, tmp_path / "out", sealed_path=sealed)
    assert sealed.read_bytes() == b'["keep",  "me"]\n'


def test_prepare_writes_sealed_when_absent(tmp_path):
    sealed = tmp_path / "sealed.json"
    prepare(FIXTURE, tmp_path / "out", sealed_path=sealed)
    assert json.loads(sealed.read_text()) == sorted(json.loads(sealed.read_text()))
    assert len(json.loads(sealed.read_text())) == 3


def test_prepare_counts(tmp_path):
    counts = prepare(FIXTURE, tmp_path / "out", sealed_path=tmp_path / "s.json")
    assert counts["respondents_used"] == 29 and counts["respondents_skipped"] == 1
    assert counts["products"] == 3
    assert counts["cells_per_wave"] == {"w1_3": 33, "w4": 33}
    ds = data.load(FIXTURE)
    ns = sorted(c.yes + c.no for c in ds.cells)
    assert (counts["answers_per_cell_min"], counts["answers_per_cell_max"]) == (ns[0], ns[-1])
    assert counts["answers_per_cell_median"] == (ns[len(ns) // 2 - 1] + ns[len(ns) // 2]) / 2
    assert counts["development"] + counts["sealed"] == 3


def test_prepared_round_trips(tmp_path):
    prepare(FIXTURE, tmp_path / "out", sealed_path=tmp_path / "s.json")
    assert load_prepared(tmp_path / "out") == data.load(FIXTURE)


def test_cli_has_prepare_and_personas():
    p = build_parser()
    assert p.parse_args(["prepare"]).data_dir == "bench/data/twin2k"
    assert p.parse_args(["personas"]).command == "personas"
