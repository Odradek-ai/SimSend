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

Run from `backend/` (OASIS needs `./log` there). The reference of every command:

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

## Order of steps for the owner

All commands run on your own Linux PC, from `backend/`. Each is free of quotes, so it can be pasted as it is. Prices
below are estimates; Mistral's price page gives the exact euro figures.

### 0. Set up

- Copy `bench/setups.example.json` to `bench/setups.json`. It holds two setups: `local` (a local model, costs
  nothing) and `mistral-prod` (the models SimSend runs in production). Keys are never written in the file: each model
  names an environment variable in `key_env`, and the key is read from it.
- Leave `price_in` and `price_out` as `null` in `setups.json`. A run with a `null` price cannot be costed, so `run`
  asks for `--yes` before it spends anything. Fill the prices in from Mistral's price page if you want the estimate.
- The special setup `env` reads the backend `.env`, as the app does. It is the default for `run` and `check`.
- Confirm the models the production server runs. This is the only command typed into the server (in PuTTY):

  `grep -E ^LLM_MODEL_NAME\|^SWARM_LLM_MODEL_NAME\|^LLM_BOOST_MODEL_NAME /opt/SimSend/.env`

  `mistral-prod` in `setups.json` must name the same models.

### 1. Download the files

Get the 8 files listed under "Files to download" into `backend/bench/data/twin2k/`. Cost: nothing. (Downloading
them is the owner's step; the files are CC BY 4.0, attribution below.)

### 2. Prepare

`python -m bench.twin2k prepare`

Writes `bench/data/twin2k/prepared/cells.json`, prints the counts, and writes `sealed.json` once. Cost: nothing.

### 3. A quick local check

The crowd files live side by side in `bench/data/twin2k/`, and `run` stops when there is more than one, so every
`run` command below names its crowd with `--crowd`. Each `personas` command prints a line `Crowd file: <path>`;
copy that path and paste it where the commands say SMALL_CROWD or BIG_CROWD.

`export ZEP_API_KEY=...` and `export OLLAMA_API_KEY=...` first (typed into your own shell, never into a file;
any value works for a local model). Then:

`python -m bench.twin2k personas --setup local --n 20`

Copy the path from the `Crowd file:` line (call it SMALL_CROWD), then:

`python -m bench.twin2k run --condition crowd --setup local --yes --crowd SMALL_CROWD`

Cost: nothing (local model). It shows that the pipeline works before money is spent.

### 4. The full development run on mistral-prod

`export LLM_API_KEY=...` (the Mistral key; `mistral-prod` reads it) and keep `ZEP_API_KEY` exported. Then build the
frozen crowd:

`python -m bench.twin2k personas --setup mistral-prod --n 300`

Cost: about 300 persona-maker calls plus one Zep graph build. The crowd is frozen to a file, so this is done once;
a rerun reuses it. Copy the path from its `Crowd file:` line (call it BIG_CROWD). Then:

`python -m bench.twin2k run --condition crowd --setup mistral-prod --yes --crowd BIG_CROWD`

`python -m bench.twin2k run --condition faceless --setup mistral-prod --yes --crowd BIG_CROWD`

`python -m bench.twin2k run --condition direct --setup mistral-prod --yes`

(`direct` uses no crowd.)

| Run | Calls | Tokens | Cost |
|---|---|---|---|
| `crowd`, 300 personas | about 26,700 | about 40.8M in, 2.7M out | about EUR 5 at Mistral Small prices |
| `faceless` | about the same as `crowd` | about the same | about the same as `crowd` |
| `direct` | a few hundred | small | cents |

`personas` costs about 300 persona-maker calls plus the Zep graph build. A rerun of `run` skips answered calls and
retries only the failed ones.

### 5. The sealed run (once)

`python -m bench.twin2k run --condition crowd --setup mistral-prod --sealed --yes --crowd BIG_CROWD`

`python -m bench.twin2k run --condition direct --setup mistral-prod --sealed --yes`

Only after the development results are read and the prompts are settled. A sealed run can be done **once per setup
and prompt**; a second one is refused. If a sealed run is interrupted, continue it by adding `--resume RUN_ID` to
the same command, replacing RUN_ID with the run ID that `run` printed on its `Run ID:` line (it is also the file
name under `bench/data/twin2k/runs/`). Cost: about 12/28 of the corresponding development run (12 sealed products
against 28 development ones), roughly 43 percent.

### 6. The check with a local SimSend
Start SimSend locally with Docker and use the models it runs. `check` must use `--setup env`, so its after-side
lines carry the real models of the local instance (a named setup would label them with models that may not be the
ones that ran):

`python -m bench.twin2k check --setup env`

Cost: about EUR 3 and 210 Zep credits for 5 runs.

### 7. The report

`python -m bench.twin2k report`

Writes `bench/data/twin2k/reports/<date>-<setup>.md`. The verdict section appears when a sealed `crowd` and a sealed
`direct` run of the same setup and prompt exist.

## Attribution

Data: Twin-2K-500 (Toubia et al., 2025), Hugging Face LLM-Digital-Twin/Twin-2K-500, licensed CC BY 4.0.

Every report repeats this line.
