"""Development/sealed product split, and `prepare`: turn the raw files into the small cells.json later steps read."""

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from statistics import median

from . import data
from .data import Arm, Cell, Dataset, Experiment, Product

SALT = "twin2k-2026-12-17"
SEALED_PATH = Path(__file__).with_name("sealed.json")


def split_products(product_ids: list[str], n_sealed: int = 12, salt: str = SALT) -> tuple[list[str], list[str]]:
    """(development, sealed). Sealed = the n_sealed smallest sha256(salt + id); independent of input order."""
    ranked = sorted(product_ids, key=lambda i: hashlib.sha256((salt + i).encode()).hexdigest())
    return sorted(ranked[n_sealed:]), sorted(ranked[:n_sealed])


def _to_json(ds: Dataset) -> dict:
    return {
        "products": [asdict(p) for p in ds.products],
        "cells": [asdict(c) for c in ds.cells],
        "experiments": [asdict(e) for e in ds.experiments],
        "pricing_question": ds.pricing_question,
        "pricing_options": list(ds.pricing_options),
        "respondents_used": ds.respondents_used,
        "respondents_skipped": ds.respondents_skipped,
    }


def _arm(a: dict) -> Arm:
    return Arm(a["experiment"], a["condition"], a["question_text"], tuple(a["options"]), a["counts"],
               None if a["values"] is None else tuple(a["values"]))


def load_prepared(out_dir: Path) -> Dataset:
    """Read back what prepare wrote."""
    raw = json.loads((Path(out_dir) / "cells.json").read_text(encoding="utf-8"))
    return Dataset(
        products=[Product(**p) for p in raw["products"]],
        cells=[Cell(**c) for c in raw["cells"]],
        experiments=[Experiment(e["id"], e["kind"], tuple(_arm(a) for a in e["arms"])) for e in raw["experiments"]],
        pricing_question=raw["pricing_question"],
        pricing_options=tuple(raw["pricing_options"]),
        respondents_used=raw["respondents_used"],
        respondents_skipped=raw["respondents_skipped"],
    )


def prepare(data_dir: Path, out_dir: Path, sealed_path: Path = SEALED_PATH) -> dict:
    """Write out_dir/cells.json, and sealed_path only if it does not exist yet. Returns (and prints) the counts."""
    ds = data.load(Path(data_dir))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "cells.json").write_text(json.dumps(_to_json(ds), indent=1), encoding="utf-8")

    dev, sealed = split_products([p.id for p in ds.products])
    sealed_path = Path(sealed_path)
    if not sealed_path.exists():
        sealed_path.write_text(json.dumps(sealed, indent=1) + "\n", encoding="utf-8")
    else:
        sealed = json.loads(sealed_path.read_text(encoding="utf-8"))
        dev = sorted(set(p.id for p in ds.products) - set(sealed))

    ns = [c.yes + c.no for c in ds.cells]
    counts = {
        "respondents_used": ds.respondents_used,
        "respondents_skipped": ds.respondents_skipped,
        "products": len(ds.products),
        "cells_per_wave": {w: sum(c.wave == w for c in ds.cells) for w in data.WAVES},
        "answers_per_cell_min": min(ns),
        "answers_per_cell_median": median(ns),
        "answers_per_cell_max": max(ns),
        "development": len(dev),
        "sealed": len(sealed),
    }
    print(f"respondents: {counts['respondents_used']} used, {counts['respondents_skipped']} skipped")
    print(f"products: {counts['products']} ({counts['development']} development / {counts['sealed']} sealed)")
    print(f"cells per wave: {counts['cells_per_wave']}")
    print(f"answers per cell: min {counts['answers_per_cell_min']}, median {counts['answers_per_cell_median']}, "
          f"max {counts['answers_per_cell_max']}")
    return counts
