"""Read the Twin-2K-500 files: pricing cells (raw exports) and experiment arms (cleaned CSV).

Standard library only. The files are data: they are parsed with csv and json, never executed. Columns are read
only by the names layout.py lists, and the depression and anxiety scales are refused outright.
"""

import csv
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

from . import layout

WAVES = ("w1_3", "w4")


class DataError(Exception):
    """The files are missing, or their layout is not what layout.py describes."""


@dataclass(frozen=True)
class Product:
    id: str
    name: str
    regular_price: float
    category: str  # the survey's product category, e.g. "Dairy Products"


@dataclass(frozen=True)
class Cell:
    product_id: str
    price_index: int  # 0..10: 0% to 200% of the regular price in 20% steps
    price: float
    wave: str  # "w1_3" or "w4"
    yes: int
    no: int

    @property
    def share(self) -> float | None:
        n = self.yes + self.no
        return None if n == 0 else self.yes / n


@dataclass(frozen=True)
class Arm:
    experiment: str
    condition: str
    question_text: str
    options: tuple[str, ...]
    counts: dict[str, int] | None  # choice experiments
    values: tuple[float, ...] | None  # numeric experiments


@dataclass(frozen=True)
class Experiment:
    id: str
    kind: str  # "choice" or "numeric"
    arms: tuple[Arm, ...]


@dataclass(frozen=True)
class Dataset:
    products: list[Product]
    cells: list[Cell]
    experiments: list[Experiment]
    pricing_question: str  # the survey's wording, with {category}, {product} and {price} slots
    pricing_options: tuple[str, ...]  # the survey's answer options, yes first
    respondents_used: int = 0  # people in the pricing study
    respondents_skipped: int = 0  # people left out of it (damaged randDollarsString)


# --- Reading files -------------------------------------------------------------------------------------------------


def _require(path: Path) -> Path:
    if not path.is_file():
        raise DataError(f"missing file {path} (see backend/bench/twin2k/README.md for what to download)")
    return path


def _columns(path: Path, names: Sequence[str], header_rows: int = 1) -> Iterator[tuple[str, ...]]:
    """Yield, per data row, the values of the named columns only. The first header row holds the names."""
    for name in names:
        if layout.is_health_column(name):
            raise DataError(f"refusing to read health-scale column {name!r}")
    _require(path)
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if header is None:
            raise DataError(f"{path.name}: empty file")
        for _ in range(header_rows - 1):
            next(reader, None)
        where: dict[str, list[int]] = defaultdict(list)
        for i, h in enumerate(header):
            where[h].append(i)
        positions = []
        for name in names:
            found = where.get(name, [])
            if not found:
                raise DataError(f"{path.name}: missing column {name!r}")
            if len(found) > 1:
                raise DataError(f"{path.name}: column {name!r} appears {len(found)} times")
            positions.append(found[0])
        for row in reader:
            if row:
                yield tuple(row[p] if p < len(row) else "" for p in positions)


def _catalogue(data_dir: Path) -> dict[str, dict]:
    """The catalogue entries this harness uses (pricing and experiment questions), by QuestionID."""
    path = _require(data_dir / layout.CATALOGUE_FILE)
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise DataError(f"{path.name}: not valid JSON ({e})") from e
    if not isinstance(entries, list):
        raise DataError(f"{path.name}: expected a list of questions")
    wanted = set(layout.EXPERIMENT_QIDS)
    out: dict[str, dict] = {}
    for entry in entries:
        qid = entry.get("QuestionID") if isinstance(entry, dict) else None
        if not isinstance(qid, str) or not (qid in wanted or layout.PRICING_QID.match(qid)):
            continue
        if qid in out:
            raise DataError(f"{path.name}: question {qid} appears twice")
        out[qid] = entry
    return out


# --- Prices --------------------------------------------------------------------------------------------------------

_MONEY = re.compile(r"^\$(\d[\d,]*(?:\.\d+)?)$")
_AMOUNT = re.compile(r"^\$(\d[\d,]*(?:\.\d+)?)")


def _price(text: str) -> float:
    t = text.strip()
    if t == layout.FREE_PRICE:
        return 0.0
    m = _MONEY.match(t)
    if not m:
        raise DataError(f"unreadable price {text!r}")
    return round(float(m.group(1).replace(",", "")), 2)


def _entries(text: str, n_products: int) -> list[tuple[int, float]] | None:
    """A person's (loop, price) list in display order, or None if it is not n distinct loops (a refresh)."""
    if not text.strip():
        return None
    parts = text.split(";")
    if parts[0] != layout.PRICE_STRING_PREFIX:
        raise DataError(f"{layout.PRICE_STRING_COLUMN} does not start with {layout.PRICE_STRING_PREFIX}: {text[:40]!r}")
    out = []
    for part in parts[1:]:
        loop, sep, price = part.partition(":")
        if not sep or not loop.strip().isdigit():
            raise DataError(f"unreadable {layout.PRICE_STRING_COLUMN} entry {part!r}")
        out.append((int(loop), _price(price)))
    if len(out) != n_products or len({loop for loop, _ in out}) != n_products:
        return None
    return out


# --- Pricing -------------------------------------------------------------------------------------------------------


def _template(m: re.Match) -> str:
    """The matched text with its category, name and price spans turned into format slots."""
    text, out, pos = m.string, [], 0
    for group, slot in (("category", "{category}"), ("name", "{product}"), ("price", "{price}")):
        out += [text[pos:m.start(group)].replace("{", "{{").replace("}", "}}"), slot]
        pos = m.end(group)
    out.append(text[pos:].replace("{", "{{").replace("}", "}}"))
    return "".join(out)


def _catalogue_products(catalogue: dict[str, dict]):
    """For QID9_1..QID9_n, in order: (QuestionID, category, name, respondent 1's price), plus the shared question
    template and answer options."""
    numbered = sorted((int(m.group(1)), qid) for qid in catalogue if (m := layout.PRICING_QID.match(qid)))
    if not numbered:
        raise DataError(f"{layout.CATALOGUE_FILE}: no pricing questions (QID9_n)")
    if [k for k, _ in numbered] != list(range(1, len(numbered) + 1)):
        raise DataError(f"{layout.CATALOGUE_FILE}: pricing questions are not QID9_1..QID9_{len(numbered)}")
    out, template = [], None
    expected_options = (layout.YES_LABEL, layout.NO_LABEL)
    for _, qid in numbered:
        m = layout.CATALOGUE_PRICING_TEXT.match(str(catalogue[qid].get("QuestionText", "")).strip())
        if not m:
            raise DataError(f"{layout.CATALOGUE_FILE}: {qid} text does not match the pricing wording")
        this = _template(m)
        if template is None:
            template = this
        elif this != template:
            raise DataError(f"{layout.CATALOGUE_FILE}: {qid} wording differs from QID9_1's")
        options = tuple(catalogue[qid].get("Options") or ())
        if options != expected_options:
            raise DataError(f"{layout.CATALOGUE_FILE}: {qid} options {list(options)} are not {list(expected_options)}")
        out.append((qid, m["category"].strip(), m["name"].strip(), _price(m["price"])))
    return out, template, expected_options


def _tally(counts, key, answer: str, file: str, column: str) -> None:
    a = answer.strip()
    if not a:
        return
    if a == layout.YES_LABEL:
        counts[key][0] += 1
    elif a == layout.NO_LABEL:
        counts[key][1] += 1
    else:
        raise DataError(f"{file}: column {column!r}: unexpected answer {answer!r}")


def _load_pricing(data_dir: Path, catalogue: dict[str, dict]):
    listed, template, options = _catalogue_products(catalogue)
    n = len(listed)
    w3 = _require(data_dir / layout.RAW_W3_FILE)
    w4 = _require(data_dir / layout.RAW_W4_FILE)
    hdr = layout.RAW_HEADER_ROWS

    strings: dict[str, str] = {}
    for twin, text in _columns(w3, [layout.RAW_ID_COLUMN, layout.PRICE_STRING_COLUMN], hdr):
        if twin in strings:
            raise DataError(f"{w3.name}: {layout.RAW_ID_COLUMN} {twin} appears twice")
        strings[twin] = text
    kept: dict[str, list[tuple[int, float]]] = {}
    for twin, text in strings.items():
        entries = _entries(text, n)
        if entries is not None:
            kept[twin] = entries
    skipped = len(strings) - len(kept)

    reference = kept.get(layout.REFERENCE_RESPONDENT)
    if reference is None:
        raise DataError(f"{w3.name}: respondent {layout.REFERENCE_RESPONDENT} is missing or has a damaged "
                        f"{layout.PRICE_STRING_COLUMN}; cannot map catalogue products to loops")
    names: dict[int, str] = {}
    categories: dict[int, str] = {}
    for (qid, category, name, listed_price), (loop, price) in zip(listed, reference):
        if listed_price != price:
            raise DataError(f"{qid}: catalogue price ${listed_price:.2f} differs from respondent "
                            f"{layout.REFERENCE_RESPONDENT}'s ${price:.2f} for loop {loop}")
        names[loop] = name
        categories[loop] = category

    points: dict[int, set[float]] = defaultdict(set)
    for twin, entries in kept.items():
        for loop, price in entries:
            if loop not in names:
                raise DataError(f"{w3.name}: respondent {twin} saw loop {loop}, which is not in the catalogue")
            points[loop].add(price)
    ladders: dict[int, list[float]] = {}
    for loop in sorted(names):
        ladder = sorted(points[loop])
        if len(ladder) != layout.N_PRICE_POINTS:
            raise DataError(f"loop {loop} ({names[loop]}): {len(ladder)} distinct prices, "
                            f"expected {layout.N_PRICE_POINTS}")
        ladders[loop] = ladder
    index_of = {loop: {p: i for i, p in enumerate(ladder)} for loop, ladder in ladders.items()}

    counts: dict[tuple[int, int, str], list[int]] = defaultdict(lambda: [0, 0])
    loops = sorted(names)
    w3_cols = [layout.W3_ANSWER_COLUMN.format(loop=loop) for loop in loops]
    for row in _columns(w3, [layout.RAW_ID_COLUMN, *w3_cols], hdr):
        entries = kept.get(row[0])
        if entries is None:
            continue
        price_of = dict(entries)
        for loop, answer, col in zip(loops, row[1:], w3_cols):
            _tally(counts, (loop, index_of[loop][price_of[loop]], "w1_3"), answer, w3.name, col)

    w4_cols = [layout.W4_ANSWER_COLUMN.format(position=k) for k in range(1, n + 1)]
    for row in _columns(w4, [layout.RAW_ID_COLUMN, layout.PRICE_STRING_COLUMN, *w4_cols], hdr):
        twin, text, answers = row[0], row[1], row[2:]
        entries = kept.get(twin)
        if entries is None:
            if twin not in strings:
                skipped += 1  # in wave 4 only: no wave 3 record to check the prices against
            continue
        if text != strings[twin]:
            raise DataError(f"{w4.name}: respondent {twin}'s {layout.PRICE_STRING_COLUMN} differs from wave 3")
        for (loop, price), answer, col in zip(entries, answers, w4_cols):
            _tally(counts, (loop, index_of[loop][price], "w4"), answer, w4.name, col)

    products = sorted((Product(layout.product_id(loop), names[loop], ladders[loop][layout.REGULAR_PRICE_INDEX],
                               categories[loop]) for loop in loops), key=lambda p: p.id)
    cells = [Cell(layout.product_id(loop), i, ladders[loop][i], wave, *counts[(loop, i, wave)])
             for wave in WAVES for loop in loops for i in range(layout.N_PRICE_POINTS)]
    return products, cells, template, options, len(kept), skipped


# --- Experiments ---------------------------------------------------------------------------------------------------


def _number(text: str, column: str) -> float:
    try:
        value = float(text.replace(",", "").strip())
    except ValueError:
        raise DataError(f"{layout.EXPERIMENTS_FILE}: column {column!r}: not a number: {text!r}") from None
    if not math.isfinite(value):
        raise DataError(f"{layout.EXPERIMENTS_FILE}: column {column!r}: not a number: {text!r}")
    return value


def _amount(label: str) -> float:
    m = _AMOUNT.match(label.strip())
    if not m:
        raise DataError(f"option {label!r} has no dollar amount")
    return float(m.group(1).replace(",", ""))


def _load_experiments(data_dir: Path, catalogue: dict[str, dict]) -> list[Experiment]:
    for qid in layout.EXPERIMENT_QIDS:
        if qid not in catalogue:
            raise DataError(f"{layout.CATALOGUE_FILE}: missing question {qid}")
    path = data_dir / layout.EXPERIMENTS_FILE
    cols = list(layout.EXPERIMENT_COLUMNS)
    answers: dict[str, list[str]] = {c: [] for c in cols}
    for row in _columns(path, [layout.EXPERIMENTS_ID_COLUMN, *cols]):
        pid, values = row[0], dict(zip(cols, row[1:]))
        for exp in layout.EXPERIMENTS:
            answered = [a.answer_column for a in exp.arms if values[a.answer_column].strip()]
            if len(answered) > 1:
                raise DataError(f"{path.name}: respondent {pid} answered more than one arm of {exp.id}")
        for col, value in values.items():
            if value.strip():
                answers[col].append(value.strip())

    experiments = []
    for exp in layout.EXPERIMENTS:
        arms = []
        for a in exp.arms:
            text = " ".join(str(catalogue[q].get("QuestionText", "")).strip() for q in a.text_qids)
            options = tuple(catalogue[a.options_qid].get("Options") or ()) if a.options_qid else ()
            got = answers[a.answer_column]
            unknown = sorted({v for v in got if options and v not in options})
            if unknown:
                raise DataError(f"{path.name}: column {a.answer_column!r}: answers not among the options: {unknown}")
            if exp.kind == "choice":
                if not options:
                    raise DataError(f"{layout.CATALOGUE_FILE}: {a.options_qid} has no options")
                counts = {o: 0 for o in options}
                for v in got:
                    counts[v] += 1
                arms.append(Arm(exp.id, a.condition, text, options, counts, None))
            else:
                if options:
                    amounts = {o: _amount(o) for o in options}
                    values = tuple(amounts[v] for v in got)
                else:
                    values = tuple(_number(v, a.answer_column) for v in got)
                arms.append(Arm(exp.id, a.condition, text, options, None, values))
        experiments.append(Experiment(exp.id, exp.kind, tuple(arms)))
    return experiments


# --- Entry point ---------------------------------------------------------------------------------------------------


def load(data_dir: Path) -> Dataset:
    """Read everything the benchmark needs from the downloaded Twin-2K-500 files in data_dir."""
    data_dir = Path(data_dir)
    catalogue = _catalogue(data_dir)
    for rel in (layout.RAW_W3_FILE, layout.RAW_W4_FILE, layout.EXPERIMENTS_FILE):
        _require(data_dir / rel)
    products, cells, template, options, used, skipped = _load_pricing(data_dir, catalogue)
    experiments = _load_experiments(data_dir, catalogue)
    return Dataset(products, cells, experiments, template, options, used, skipped)
