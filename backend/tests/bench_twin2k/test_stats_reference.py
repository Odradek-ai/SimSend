"""Reference points: MAE, the retest ceiling and the sampling-noise floor."""

import pytest

from bench.twin2k import layout
from bench.twin2k.data import Cell
from bench.twin2k.stats import mae, retest_mae, sample_floor


def test_mae_known_values():
    assert mae([(0.2, 0.5), (0.4, 0.4)]) == pytest.approx(0.15)


def test_retest_value():
    cells = [Cell("p", 0, 1.0, "w1_3", 8, 2), Cell("p", 0, 1.0, "w4", 6, 4),
             Cell("p", 1, 2.0, "w1_3", 5, 5), Cell("p", 1, 2.0, "w4", 5, 5)]
    assert retest_mae(cells) == pytest.approx(0.1)


def test_retest_none_without_wave4(monkeypatch):
    monkeypatch.setattr(layout, "PRICING_IN_WAVE4", False)
    assert retest_mae([Cell("p", 0, 1.0, "w1_3", 8, 2)]) is None


def test_floor_shrinks_with_bigger_samples():
    real = [Cell("p", i, float(i), "w1_3", 10 + i, 20 - i) for i in range(5)]
    small = sample_floor(real, {("p", i): 20 for i in range(5)}, b=200)
    big = sample_floor(real, {("p", i): 400 for i in range(5)}, b=200)
    assert big < small
    assert big == sample_floor(real, {("p", i): 400 for i in range(5)}, b=200)
