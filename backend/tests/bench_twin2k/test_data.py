"""Reading the Twin-2K-500 files: pricing cells from the raw exports, experiments from the cleaned CSV.

The fixture in fixtures/twin2k/ is made up but copies the real layout: 3 header rows in the raw exports, TWIN_ID,
randDollarsString with its backtick prefix entry, wave 3 answers by loop (`<L>_choice questions`) and wave 4
answers by display position (`<k>_Q295`). Products are loops 7, 2 and 5 at regular prices $5.00, $2.50 and $10.00.
Respondent i (1..29) sees loop L at price index (i + offset) % 11, with offsets 0, 3 and 6. Respondent 30 has a
refresh-damaged price string (one entry too many) and must be left out.
"""

import csv
import json
import shutil
from pathlib import Path

import pytest

from bench.twin2k import data, layout
from bench.twin2k.data import Cell, DataError, load

FIXTURE = Path(__file__).parent / "fixtures" / "twin2k"
W3 = "raw/wave_3_labels_anonymized.csv"
W4 = "raw/wave_4_labels_anonymized.csv"


def _cells(ds):
    return {(c.product_id, c.price_index, c.wave): c for c in ds.cells}


def _copy(tmp_path):
    dst = tmp_path / "twin2k"
    shutil.copytree(FIXTURE, dst)
    return dst


def _rewrite_raw(path: Path, fn):
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    rows = fn(rows)
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)


def test_load_builds_cells_per_product_price_and_wave():
    ds = load(FIXTURE)
    assert len(ds.cells) == 3 * 11 * 2
    cells = _cells(ds)

    # Wave 3, loop 7: yes iff price index <= 5. Index 0 is reached by respondents 11 and 22 only.
    c = cells[("loop07", 0, "w1_3")]
    assert (c.yes, c.no, c.price, c.share) == (2, 0, 0.0, 1.0)
    c = cells[("loop07", 6, "w1_3")]
    assert (c.yes, c.no, c.price, c.share) == (0, 3, 6.0, 0.0)
    # Loop 2: yes iff respondent is even. Index 4 <- respondents 1, 12, 23; index 0 <- 8, 19.
    c = cells[("loop02", 4, "w1_3")]
    assert (c.yes, c.no, c.price) == (1, 2, 2.0)
    assert c.share == pytest.approx(1 / 3)
    c = cells[("loop02", 0, "w1_3")]
    assert (c.yes, c.no, c.price, c.share) == (1, 1, 0.0, 0.5)
    # Loop 5: yes iff price index < 3.
    c = cells[("loop05", 2, "w1_3")]
    assert (c.yes, c.no, c.price) == (3, 0, 4.0)
    c = cells[("loop05", 10, "w4")]
    assert (c.yes, c.no, c.price) == (0, 3, 20.0)

    for wave in ("w1_3", "w4"):
        assert sum(c.yes + c.no for c in ds.cells if c.wave == wave) == 29 * 3


def test_wave4_is_read_by_display_position():
    # In wave 4 everyone says yes to loop 7 and no to loop 2, whatever position the product was shown in.
    ds = load(FIXTURE)
    w4 = [c for c in ds.cells if c.wave == "w4"]
    loop7 = [c for c in w4 if c.product_id == "loop07"]
    loop2 = [c for c in w4 if c.product_id == "loop02"]
    assert sum(c.no for c in loop7) == 0 and sum(c.yes for c in loop7) == 29
    assert sum(c.yes for c in loop2) == 0 and sum(c.no for c in loop2) == 29


def test_respondent_with_damaged_price_string_is_skipped():
    # Respondent 30 says yes to everything; if counted, wave 4 loop 2 would have a yes.
    ds = load(FIXTURE)
    assert ds.respondents_used == 29
    assert ds.respondents_skipped == 1
    assert all(c.yes == 0 for c in ds.cells if c.wave == "w4" and c.product_id == "loop02")


def test_cell_share_is_none_without_answers():
    assert Cell("loop07", 3, 3.0, "w1_3", 0, 0).share is None
    assert Cell("loop07", 3, 3.0, "w1_3", 1, 3).share == 0.25


def test_products_have_names_and_regular_prices():
    ds = load(FIXTURE)
    by_id = {p.id: p for p in ds.products}
    assert [p.id for p in ds.products] == ["loop02", "loop05", "loop07"]
    assert by_id["loop07"].name == "Test Butter, 1 lb"
    assert by_id["loop07"].regular_price == 5.0
    assert by_id["loop02"].name == "Test Pain Caplets, 100 Ct"
    assert by_id["loop02"].regular_price == 2.5
    assert by_id["loop05"].regular_price == 10.0
    assert by_id["loop07"].category == "Dairy Products"
    assert by_id["loop02"].category == "Pain Remedies"
    assert by_id["loop05"].category == "Cat Food"


def test_pricing_question_is_the_catalogue_wording_with_slots():
    ds = load(FIXTURE)
    q = ds.pricing_question
    assert all(slot in q for slot in ("{category}", "{product}", "{price}"))
    assert q.startswith("Please consider the following product category: {category}.")
    assert "in that category: {product}." in q
    assert q.endswith("Would you or would you not purchase this product?")
    # Respondent 1's first product (QID9_1) is loop 2 at $2.00: the template reproduces the catalogue text exactly.
    cat = {e["QuestionID"]: e for e in json.loads((FIXTURE / "question_catalog.json").read_text())}
    p = {p.id: p for p in ds.products}["loop02"]
    assert q.format(category=p.category, product=p.name, price="$2.00") == cat["QID9_1"]["QuestionText"]


def test_pricing_question_must_be_the_same_for_every_product(tmp_path):
    d = _copy(tmp_path)
    path = d / "question_catalog.json"
    cat = json.loads(path.read_text())
    for q in cat:
        if q["QuestionID"] == "QID9_2":
            q["QuestionText"] = q["QuestionText"].replace("Would you or would you not", "Would you")
    path.write_text(json.dumps(cat))
    with pytest.raises(DataError, match="QID9_2"):
        load(d)


def test_pricing_options_come_from_the_catalogue():
    ds = load(FIXTURE)
    assert ds.pricing_options == (layout.YES_LABEL, layout.NO_LABEL)


def test_pricing_options_that_differ_raise(tmp_path):
    d = _copy(tmp_path)
    path = d / "question_catalog.json"
    cat = json.loads(path.read_text())
    for q in cat:
        if q["QuestionID"] == "QID9_3":
            q["Options"] = ["Yes", "No"]
    path.write_text(json.dumps(cat))
    with pytest.raises(DataError, match="QID9_3"):
        load(d)


def test_experiments_have_arms_with_counts_or_values():
    ds = load(FIXTURE)
    ex = {e.id: e for e in ds.experiments}
    assert set(ex) == {"framing", "absolute_relative", "anchoring_african", "anchoring_redwood", "wta_wtp"}

    absolute = ex["absolute_relative"]
    assert absolute.kind == "choice"
    calc, jacket = absolute.arms
    assert (calc.condition, jacket.condition) == ("calculator", "jacket")
    assert calc.options == ("Yes", "No")
    assert calc.counts == {"Yes": 10, "No": 4}
    assert jacket.counts == {"Yes": 5, "No": 10}
    assert calc.values is None
    assert calc.question_text == "Drive for the calculator?"

    african = ex["anchoring_african"]
    assert african.kind == "numeric"
    low, high = african.arms
    assert (low.condition, high.condition) == ("low", "high")
    assert low.values == tuple(float(10 + p) for p in range(1, 16))
    assert len(high.values) == 14
    assert low.counts is None and low.options == ()
    assert low.question_text == "More or fewer than 12? How many?"

    redwood_low = ex["anchoring_redwood"].arms[0]
    assert redwood_low.values[0] == 1200.0  # "1,200" in the file

    wtp, wta = ex["wta_wtp"].arms
    assert (wtp.condition, wta.condition) == ("wtp", "wta")
    assert wta.options == ("$10", "$100", "$1,000", "$5,000,000 or more")
    # respondents 11..20 answered DOLLARS[p % 4]
    assert sorted(wta.values) == sorted([10.0, 100.0, 1000.0, 5_000_000.0][p % 4] for p in range(11, 21))

    framing = ex["framing"]
    assert framing.kind == "choice"
    assert sum(framing.arms[0].counts.values()) == 15  # odd respondents
    assert sum(framing.arms[1].counts.values()) == 15


def test_missing_file_names_the_file(tmp_path):
    with pytest.raises(DataError, match="question_catalog.json"):
        load(tmp_path)


def test_missing_column_names_the_column(tmp_path):
    d = _copy(tmp_path)

    def drop(rows):
        i = rows[0].index("5_choice questions")
        return [r[:i] + r[i + 1:] for r in rows]

    _rewrite_raw(d / W3, drop)
    with pytest.raises(DataError, match="5_choice questions"):
        load(d)


def test_loop_without_eleven_prices_raises(tmp_path):
    d = _copy(tmp_path)

    def merge_top_price(rows):
        # Loop 5's 200% price ($20.00) becomes its 180% price, leaving 10 distinct prices.
        return [[v.replace("5:$20.00", "5:$18.00") for v in r] for r in rows]

    _rewrite_raw(d / W3, merge_top_price)
    _rewrite_raw(d / W4, merge_top_price)
    with pytest.raises(DataError, match="11"):
        load(d)


def test_catalogue_price_mismatch_raises(tmp_path):
    d = _copy(tmp_path)
    path = d / "question_catalog.json"
    cat = json.loads(path.read_text())
    for q in cat:
        if q["QuestionID"] == "QID9_1":
            q["QuestionText"] = q["QuestionText"].replace("priced at: $2.00", "priced at: $2.50")
    path.write_text(json.dumps(cat))
    with pytest.raises(DataError, match="QID9_1"):
        load(d)


def test_health_scales_never_read(monkeypatch):
    requested = []
    real = data._columns

    def spy(path, names, header_rows=1):
        requested.extend(names)
        return real(path, names, header_rows)

    monkeypatch.setattr(data, "_columns", spy)
    ds = load(FIXTURE)
    assert requested
    allowed = set(layout.EXPERIMENT_COLUMNS) | set(layout.pricing_columns(len(ds.products), [2, 5, 7]))
    allowed |= {layout.EXPERIMENTS_ID_COLUMN, layout.RAW_ID_COLUMN, layout.PRICE_STRING_COLUMN}
    assert set(requested) <= allowed
    for name in requested:
        assert not layout.is_health_column(name), name
    # The trap columns in the fixture are never asked for.
    assert not {"QID125_1", "QID126_1", "Beck Depression 1 _1", "QID9_1"} & set(requested)


def test_health_columns_are_refused(tmp_path):
    with pytest.raises(DataError, match="health"):
        list(data._columns(FIXTURE / "wave1_3_response_label.csv", ["pid", "QID125_1"]))
