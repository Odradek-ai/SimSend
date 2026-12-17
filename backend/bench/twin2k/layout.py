"""Where things are in the Twin-2K-500 files (checked on the real files, 2026-12-17).

Only data.py reads the files, and it asks for columns by the names below and nothing else.
"""

import re
from typing import Iterable, NamedTuple

# --- Files (paths under the data dir) ---------------------------------------------------------------------------

CATALOGUE_FILE = "question_catalog.json"  # one entry per question block, with text, options and csv_columns
EXPERIMENTS_FILE = "wave1_3_response_label.csv"  # cleaned answers as option text; experiments are read from here
RAW_W3_FILE = "raw/wave_3_labels_anonymized.csv"  # raw Qualtrics export, wave 3: pricing answers by loop
RAW_W4_FILE = "raw/wave_4_labels_anonymized.csv"  # raw Qualtrics export, wave 4: pricing retest by display position
RAW_HEADER_ROWS = 3  # raw exports: column names, question text, ImportId; data starts on row 4

# --- Pricing study ------------------------------------------------------------------------------------------------

PRICING_IN_WAVE4 = True  # wave 4 repeats all 40 purchase questions (`<k>_Q295`), at the same price per person
PRICING_QID = re.compile(r"^QID9_(\d+)$")  # catalogue QID9_n = respondent 1's n-th product (the text has its price)
# Never read QID9_* from the cleaned CSVs: there QID9_n is each person's n-th shown product, and the price is absent.
RAW_ID_COLUMN = "TWIN_ID"  # respondent key in both raw exports (equals `pid` in the cleaned CSVs)
PRICE_STRING_COLUMN = "randDollarsString"  # per person: `<loop>:$<price>` entries joined by ";", in display order
PRICE_STRING_PREFIX = '`""`'  # first ";"-entry of every randDollarsString; not a product
FREE_PRICE = "$0 (product is free)"  # how a 0% price is written in randDollarsString (the catalogue says "$0.00")
W3_ANSWER_COLUMN = "{loop}_choice questions"  # wave 3 answer, keyed by loop number (= product)
W4_ANSWER_COLUMN = "{position}_Q295"  # wave 4 answer, keyed by display position (1-based) in randDollarsString
REFERENCE_RESPONDENT = "1"  # TWIN_ID whose display order the catalogue's QID9_1..QID9_40 follow
N_PRICE_POINTS = 11  # each loop has 11 distinct prices across people: 0% to 200% of regular in 20% steps
REGULAR_PRICE_INDEX = 5  # the 6th of the 11 sorted prices (100%) is the regular price
YES_LABEL = "Yes, I would purchase the product"  # answer option 1
NO_LABEL = "No, I would not purchase the product"  # answer option 2
# The catalogue's QID9_n text; category and name differ per product, the price is respondent 1's.
CATALOGUE_PRICING_TEXT = re.compile(
    r"^Please consider the following product category: (?P<category>.+?)\. Suppose you are in a grocery store, "
    r"and you see the following product in that category: (?P<name>.+)\. The product is priced at: "
    r"(?P<price>.+?)\. Would you or would you not purchase this product\?$"
)
# The survey's purchase wording with slots. The survey also named a product category first ("Please consider the
# following product category: X."); Product has no category, so that sentence and "in that category" are dropped.
PRICING_WORDING = (
    "Suppose you are in a grocery store, and you see the following product: {product}. "
    "The product is priced at: {price}. Would you or would you not purchase this product?"
)


def product_id(loop: int) -> str:
    """Stable product ID from the survey's loop number (zero-padded so IDs sort in loop order)."""
    return f"loop{loop:02d}"


def pricing_columns(n_products: int, loops: Iterable[int]) -> tuple[str, ...]:
    """Every raw answer column the pricing study reads, for both waves."""
    w3 = tuple(W3_ANSWER_COLUMN.format(loop=loop) for loop in sorted(loops))
    w4 = tuple(W4_ANSWER_COLUMN.format(position=k) for k in range(1, n_products + 1))
    return w3 + w4


# --- Experiments (between-subject; each person saw one arm) ----------------------------------------------------
# Read from EXPERIMENTS_FILE (the first answers, waves 1-3). Wave 4 repeats them; the retest is not used here.
# Arm membership was cross-checked against the raw wave 4 condition columns (`disease`, `absolute`, `african`,
# `redwood`, `Thaler`): every respondent's answered column matches their recorded condition, 2058 of 2058.

EXPERIMENTS_ID_COLUMN = "pid"  # respondent key in the cleaned CSVs


class ArmLayout(NamedTuple):
    condition: str
    text_qids: tuple[str, ...]  # catalogue questions whose text is shown, in order (anchor question first)
    answer_column: str  # cleaned-CSV column holding the answer
    options_qid: str | None  # catalogue question whose Options are the answer options (None: free number)


class ExperimentLayout(NamedTuple):
    id: str
    kind: str  # "choice": counts per option; "numeric": one number per answer
    arms: tuple[ArmLayout, ...]


EXPERIMENTS = (
    # Asian disease problem. Options: "I strongly favor program A" ... "I strongly favor program B" (6 points).
    ExperimentLayout("framing", "choice", (
        ArmLayout("gain", ("QID157",), "QID157", "QID157"),
        ArmLayout("loss", ("QID158",), "QID158", "QID158"),
    )),
    # Drive 10 minutes to save $10 on a $30 calculator vs on a $250 jacket. Options: "Yes", "No".
    ExperimentLayout("absolute_relative", "choice", (
        ArmLayout("calculator", ("QID183",), "QID183", "QID183"),
        ArmLayout("jacket", ("QID184",), "QID184", "QID184"),
    )),
    # Anchor (more or fewer than 12 / 65?), then a free estimate (TE, number). Values are the estimates.
    ExperimentLayout("anchoring_african", "numeric", (
        ArmLayout("low", ("QID163", "QID164"), "QID164_TEXT", None),
        ArmLayout("high", ("QID165", "QID166"), "QID166_TEXT", None),
    )),
    # Anchor (more or less than 85 / 1000 feet?), then a free estimate in feet.
    ExperimentLayout("anchoring_redwood", "numeric", (
        ArmLayout("low", ("QID167", "QID168"), "QID168_TEXT", None),
        ArmLayout("high", ("QID169", "QID170"), "QID170_TEXT", None),
    )),
    # Thaler: highest price to pay for a cure (WTP, 1 in 1,000 risk) vs lowest pay to accept the same risk (WTA).
    # Options are dollar bins "$10" ... "$5,000,000 or more"; values are each bin's dollar amount.
    # Left out: the third arm, QID191 (WTP to cut the risk from 4 to 3 in 1,000). It prices a different good, so it
    # is not part of the WTA - WTP gap; keeping it would make "WTA minus WTP" ambiguous.
    ExperimentLayout("wta_wtp", "numeric", (
        ArmLayout("wtp", ("QID189",), "QID189", "QID189"),
        ArmLayout("wta", ("QID190",), "QID190", "QID190"),
    )),
)

EXPERIMENT_COLUMNS = tuple(a.answer_column for e in EXPERIMENTS for a in e.arms)  # the only cleaned columns read
EXPERIMENT_QIDS = tuple(sorted({q for e in EXPERIMENTS for a in e.arms
                                for q in a.text_qids + ((a.options_qid,) if a.options_qid else ())}))

# --- Never read --------------------------------------------------------------------------------------------------
# Beck Anxiety Inventory (QID125) and Beck Depression Inventory (QID126-QID147, intro blocks QID127/QID240).
# In the raw wave 3 export the BDI columns are named "Beck Depression 1 _<k>" and "D<n>_<k>".
HEALTH_QIDS = ("QID125",) + tuple(f"QID{n}" for n in range(126, 148)) + ("QID240",)
_HEALTH_COLUMN = re.compile(r"^(?:(?:%s)(?:_.*)?|Beck .*|D\d+_\d+)$" % "|".join(HEALTH_QIDS))


def is_health_column(name: str) -> bool:
    """True for any column of the depression or anxiety scales."""
    return bool(_HEALTH_COLUMN.match(name.strip()))
