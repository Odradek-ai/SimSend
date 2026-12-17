# Twin-2K-500 benchmark

An offline harness that scores SimSend's simulated customers against real answers from US adults.

Data: **Twin-2K-500** (Toubia et al., 2025), Hugging Face dataset `LLM-Digital-Twin/Twin-2K-500`, licensed
CC BY 4.0. Attribution: *Toubia et al., 2025, Twin-2K-500.*

## Files to download

The data is not in git. Download these 8 files from the Hugging Face dataset `LLM-Digital-Twin/Twin-2K-500` into
`backend/bench/data/twin2k/` (ignored by git):

| Path in the HF repo | Save as (under `backend/bench/data/twin2k/`) |
|---|---|
| `question_catalog_and_human_response_csv/question_catalog.json` | `question_catalog.json` |
| `question_catalog_and_human_response_csv/question_catalog_README.md` | `question_catalog_README.md` |
| `question_catalog_and_human_response_csv/wave1_3_response.csv` | `wave1_3_response.csv` |
| `question_catalog_and_human_response_csv/wave1_3_response_label.csv` | `wave1_3_response_label.csv` |
| `question_catalog_and_human_response_csv/wave4_response.csv` | `wave4_response.csv` |
| `question_catalog_and_human_response_csv/wave4_response_label.csv` | `wave4_response_label.csv` |
| `raw_data/wave_3_labels_anonymized.csv` | `raw/wave_3_labels_anonymized.csv` |
| `raw_data/wave_4_labels_anonymized.csv` | `raw/wave_4_labels_anonymized.csv` |

Each file can be fetched from
`https://huggingface.co/datasets/LLM-Digital-Twin/Twin-2K-500/resolve/main/<path in the HF repo>`.

What is read, and from where (details in `layout.py`):

- **Pricing study** (40 products, 11 price points): from the two raw exports only. The cleaned CSVs' `QID9_*`
  columns follow each person's display order and do not store the price, so they are never read. Product names
  come from `question_catalog.json`.
- **Experiments** (framing, absolute vs relative savings, anchoring x2, WTA/WTP): from `wave1_3_response_label.csv`.
- The depression and anxiety scales are never read.

The files are data: they are parsed with Python's `csv` and `json` modules and nothing in them is run.

## Commands

Run from `backend/`. More commands are added as the harness grows.

1. `python -m bench.twin2k personas --setup env --n 300` builds (or reuses) the frozen crowd.
2. `python -m bench.twin2k prepare` reads the downloaded files and writes `bench/data/twin2k/prepared/cells.json`.
3. `python -m bench.twin2k run --condition crowd|faceless|direct [--setup NAME ...] [--sealed] [--max-cost EUR] [--yes]`
   asks the questions and writes `bench/data/twin2k/runs/<run-id>.jsonl`. It prints the call count and the
   estimated cost first, and stops above `--max-cost` (default €10), or when a model has no price, unless `--yes`.
   A rerun skips answered calls and retries only failed ones. `--sealed` runs the sealed products, once per setup
   and prompt hash; `--resume RUN_ID` continues that same run (retrying its errors), the only way to go on with a
   sealed run. `--crowd` picks the crowd file when there is more than one.
4. `python -m bench.twin2k report [--run RUN_ID ...]` scores the runs and writes
   `bench/data/twin2k/reports/<date>-<setup>.md`. The default is the latest run of each condition, development and
   sealed apart. A run brings in every run file of its group (same condition, setup, crowd, prompt hash and
   sealed flag), and the last line per call counts. The verdict is given only for a sealed `crowd` and a sealed
   `direct` run of the same setup and prompt hash.
5. `python -m bench.twin2k check [--base-url http://localhost:5001] [--setup env] [--rounds 10]` drives a local
   SimSend (localhost, 127.0.0.1 or [::1] only) through 5 full runs on development products, from a brief rendered
   from `check_brief.md`. It interviews every individual agent after the rounds, then asks the same agents with no
   history, and writes `check-after` / `check-before` lines. Use the setup the local SimSend runs. A rerun skips
   products already done. The report shows the paired shift in buy share.
