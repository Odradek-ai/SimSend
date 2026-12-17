# Twin-2K-500 benchmark

An offline harness that scores SimSend's simulated customers against real answers from US adults.

Data: **Twin-2K-500** (Toubia et al., 2025), Hugging Face dataset `LLM-Digital-Twin/Twin-2K-500`, licensed
CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). Attribution: *Toubia et al., 2025, Twin-2K-500.*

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

Run from `backend/` (OASIS needs `./log` there), with the backend's own Python, `.venv/bin/python`: it has the
`openai` and `python-dotenv` packages the benchmark needs. A bare `python` may lack them, and then `personas`,
`run` and `check` fail. The reference of every command:

1. `.venv/bin/python -m bench.twin2k personas --setup env --n 300` builds (or reuses) the frozen crowd. The crowd's
   name includes the prompt hash (SimSend's persona prompts and interview prefix): after a prompt change, `run`
   refuses the old crowd, and `personas` builds a new one.
2. `.venv/bin/python -m bench.twin2k prepare` reads the downloaded files and writes
   `bench/data/twin2k/prepared/cells.json`.
3. `.venv/bin/python -m bench.twin2k run --condition crowd|faceless|direct [--setup NAME ...] [--sealed] [--max-cost EUR] [--yes]`
   asks the questions and writes `bench/data/twin2k/runs/<run-id>.jsonl`. It prints the call count and the
   estimated cost first, and stops above `--max-cost` (default €10). `--yes` switches that cap off; it is also the
   only way to run a model whose price is `null`, so leave it out of paid runs. A rerun skips answered calls and
   retries only failed ones. `--sealed` runs the sealed products, once per setup and prompt hash.
   `--resume RUN_ID` continues that same run in its own file: it asks the run's own calls that have no answer yet,
   both the failed ones and those that never got a line because the run was stopped (Ctrl-C, the PC went to
   sleep, a crash). It is the only way to finish a sealed run. `--crowd` picks the crowd file when there is more
   than one.
4. `.venv/bin/python -m bench.twin2k report [--run RUN_ID ...]` scores the runs and writes
   `bench/data/twin2k/reports/<date>-<HHMMSS>-<setup>.md` (a new file each time). The default is the latest run of
   each condition, development and sealed apart. A run brings in every run file of its group (same condition,
   setup, crowd, prompt hash and sealed flag), and the last line per call counts. The verdict is given only for a
   sealed `crowd` and a sealed `direct` run of the same setup and prompt hash, and only once both are complete: the
   report lists each sealed run's planned and answered calls, and prints "Verdict incomplete — finish with
   --resume" until every planned call is answered.
5. `.venv/bin/python -m bench.twin2k check [--base-url http://localhost:5001] [--rounds 10]` drives a local
   SimSend (localhost, 127.0.0.1 or [::1] only) through 5 full runs on development products, from a brief rendered
   from `check_brief.md`. It interviews every individual agent after the rounds, then asks the same agents with no
   history, and writes `check-after` / `check-before` lines. It runs only with the setup `env` (the default; any
   other `--setup` is refused), the models the local SimSend runs. If a simulation's rounds fail, time out or are
   interrupted, it stops that simulation before closing it, and it waits until the simulation's environment is
   alive before interviewing. A rerun skips products already done. The report shows the paired shift in buy share.

## Order of steps for the owner

All commands run on your own Linux PC, from `backend/`. Each is free of quotes, so it can be pasted as it is.

### 0. Set up

- Copy `bench/setups.example.json` to `bench/setups.json`. It holds two setups: `local` (a local model, priced at 0)
  and `mistral-prod` (the models SimSend runs in production). Keys are never written in the file: each model
  names an environment variable in `key_env`, and the key is read from it.
- Before any paid run, fill in `price_in` and `price_out` for each of the three `mistral-prod` models in
  `bench/setups.json`: euros per million input and output tokens, from Mistral's price page. With the prices in,
  `run` prints its estimate and stops when the estimate is above `--max-cost` (default €10), so no paid command
  below uses `--yes`. If an estimate is above the cap and you still want the run, raise `--max-cost` to a figure
  you accept rather than passing `--yes`.
- The special setup `env` reads the `.env` in the repo root (`SimSend/.env`, the file the app itself reads) and
  never overrides a variable already exported in your shell. Only if that file is missing does it fall back to the
  nearest `.env` above `backend/bench/twin2k/`. It is the default for `run` and the only setup `check` accepts.
- Confirm the models the production server runs. This is the only command typed into the server (in PuTTY):

  `grep -E ^LLM_MODEL_NAME\|^SWARM_LLM_MODEL_NAME\|^LLM_BOOST_MODEL_NAME /opt/SimSend/.env`

  `mistral-prod` in `setups.json` must name the same models.

### 1. Download the files

Get the 8 files listed under "Files to download" into `backend/bench/data/twin2k/`. Cost: nothing. (Downloading
them is the owner's step; the files are CC BY 4.0, attribution below.)

### 2. Prepare

`.venv/bin/python -m bench.twin2k prepare`

Writes `bench/data/twin2k/prepared/cells.json`, prints the counts, and writes `sealed.json` once. Cost: nothing.

### 3. A quick local check

The crowd files live side by side in `bench/data/twin2k/`, and `run` stops when there is more than one, so every
`run` command below names its crowd with `--crowd`. Each `personas` command prints a line `Crowd file: <path>`;
copy that path and paste it where the commands say SMALL_CROWD or BIG_CROWD.

`export ZEP_API_KEY=...` and `export OLLAMA_API_KEY=...` first (typed into your own shell, never into a file;
any value works for a local model). Then:

`.venv/bin/python -m bench.twin2k personas --setup local --n 20`

Copy the path from the `Crowd file:` line (call it SMALL_CROWD), then:

`.venv/bin/python -m bench.twin2k run --condition crowd --setup local --crowd SMALL_CROWD`

Cost: no model money (local model), but it is not free: `personas` builds a Zep graph from the brief, and the
persona maker runs Zep searches for each persona, so it uses Zep credits. It shows that the pipeline works before
money is spent on models.

### 4. The full development run on mistral-prod

Fill in the `mistral-prod` prices first (step 0). `export LLM_API_KEY=...` (the Mistral key; `mistral-prod` reads
it) and keep `ZEP_API_KEY` exported. Then build the frozen crowd:

`.venv/bin/python -m bench.twin2k personas --setup mistral-prod --n 300`

Cost: about 300 persona-maker calls, one Zep graph build and Zep searches for each persona. The crowd is frozen to
a file, so this is done once; a rerun reuses it. Copy the path from its `Crowd file:` line (call it BIG_CROWD).
Then:

`.venv/bin/python -m bench.twin2k run --condition crowd --setup mistral-prod --crowd BIG_CROWD`

`.venv/bin/python -m bench.twin2k run --condition faceless --setup mistral-prod --crowd BIG_CROWD`

`.venv/bin/python -m bench.twin2k run --condition direct --setup mistral-prod`

(`direct` uses no crowd.) Each command prints its estimate and stops above the €10 cap.

| Run | Calls | Tokens | Cost |
|---|---|---|---|
| `crowd`, 300 personas | about 26,700 | about 40.8M in, 2.7M out | about EUR 5 at Mistral Small prices |
| `faceless` | about the same as `crowd` | about the same | about the same as `crowd` |
| `direct` | a few hundred | small | cents |

A rerun of `run` skips answered calls and retries only the failed ones.

### 5. The sealed run (once)

`.venv/bin/python -m bench.twin2k run --condition crowd --setup mistral-prod --sealed --crowd BIG_CROWD`

`.venv/bin/python -m bench.twin2k run --condition direct --setup mistral-prod --sealed`

Only after the development results are read and the prompts are settled. A sealed run can be done **once per setup
and prompt**; a second one is refused. If a sealed run is interrupted (Ctrl-C, the PC went to sleep, a crash),
finish it by adding `--resume RUN_ID` to the same command, replacing RUN_ID with the run ID that `run` printed on
its `Run ID:` line (it is also the file name under `bench/data/twin2k/runs/`). The resume asks only that run's
calls that have no answer yet: the failed ones and those that were still pending when it stopped. Until both
sealed runs are complete, the report prints "Verdict incomplete — finish with --resume" instead of a verdict.
Cost: about 12/28 of the corresponding development run (12 sealed products against 28 development ones), roughly
43 percent.

### 6. The check with a local SimSend
Start SimSend locally with Docker. `check` runs only with `--setup env` (the default), so its after-side lines carry
the models of the local instance, read from the repo-root `.env` (a named setup would label them with models that
may not be the ones that ran):

`.venv/bin/python -m bench.twin2k check --setup env`

Cost: about EUR 3 and 210 Zep credits for 5 runs.

### 7. The report

`.venv/bin/python -m bench.twin2k report`

Writes `bench/data/twin2k/reports/<date>-<HHMMSS>-<setup>.md`. The verdict section appears when a sealed `crowd`
and a sealed `direct` run of the same setup and prompt exist and both are complete.

## Attribution

Data: Twin-2K-500 (Toubia et al., 2025), Hugging Face LLM-Digital-Twin/Twin-2K-500, licensed CC BY 4.0.

Licence: https://creativecommons.org/licenses/by/4.0/. Shares computed from the raw survey answers; question wording
as in the dataset.

Every report repeats these lines.
