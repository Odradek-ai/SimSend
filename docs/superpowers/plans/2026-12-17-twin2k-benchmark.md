# Twin-2K-500 Benchmark Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An offline harness in `backend/bench/twin2k/` that scores SimSend's simulated customers against the real
answers of 2,058 US adults (Twin-2K-500). It reports the score next to "ask the model directly" and the best possible
score, plus a small check of whether the social rounds move purchase answers.

**Architecture:** A CLI package with these commands: `prepare` (real data to cells and the split), `personas` (a
frozen crowd made by SimSend's own ontology, graph and persona-maker services), `run` (conditions against a named
model setup, resumable and cost-capped), `check` (5 full runs on a local SimSend instance) and `report` (Markdown).
Prompts are built to match SimSend's report interviews exactly, and a test checks them against a real OASIS
`SocialAgent`.

**Tech Stack:** Python 3.12, standard library for data and statistics, the `openai` SDK (async) for model calls,
SimSend's own services for crowd building, pytest. Run with uv: `~/.cache/uv-tool/bin/uv` (not on PATH).

**Spec:** `docs/superpowers/specs/2026-12-17-twin2k-benchmark-design.md`. Read it first; this plan argues from it.

**Deviations from the spec (decided while planning):**
- The pipeline-check briefs come from one committed template, `check_brief.md`, filled with the product and price,
  instead of 5 hand-written files. The products are picked by the split, so they aren't known until `prepare` runs.
- The cost estimate assumes **100** output tokens per crowd or faceless answer, not 20, because the report's
  interview prefix asks for 2–3 sentences. `direct` stays at 300.
- In the check, an agent counts as an individual when its profile's gender is `male` or `female`. The organization
  prompt fixes it at `other`, and profiles don't carry the entity type.
- In the check, both sides get the same final prompt text. The batch interview endpoint adds SimSend's one-line
  `INTERVIEW_PROMPT_PREFIX` on top of the report prefix, so the no-rounds side applies `optimize_interview_prompt`
  too.

## Global Constraints

- Commands run from `backend/`: `~/.cache/uv-tool/bin/uv run python -m bench.twin2k <command>`.
- Statistics use the standard library only. No new dependencies, and no pandas, numpy or scipy.
- Written fresh. Nothing is copied from the private `ab-test-advisor` repo (SimSend is AGPL).
- Never call production. `check` refuses a `--base-url` whose host isn't `localhost` or `127.0.0.1`.
- Data files live in `backend/bench/data/twin2k/` and setups in `backend/bench/setups.json`, both ignored by git.
- Unused: personality, health (depression, anxiety), cognitive and economic-game blocks. Only the pricing study and
  the five experiments are used: framing, absolute vs relative savings, anchoring (2 items), and WTA/WTP.
- Defaults: N = 300 personas, 3 price points per product per persona, 12 of 40 products sealed, split salt
  `twin2k-2026-12-17`, `--max-cost` €10, concurrency 8 per setup, bootstrap B = 2000 with seed 20261217.
- A sealed run needs `--sealed`, and runs once per (setup fingerprint, prompt hash).
- Every report and README credits: "Twin-2K-500 (Toubia et al., 2025), CC BY 4.0".
- Tests never call a real model, Zep or the network. Use fakes.
- Commit after each task with the attribution line `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Replies that aren't a bare Yes or No** (for example `Question 1: **Yes**, I would…`, `yes.`, `I would not buy
   it`). Expected: a leading `Question 1:` and markdown are stripped. `I would buy` / `I would not buy` count as
   Yes / No. Anything else is unreadable and never guessed. Tested in Task 3.
2. **A rerun after the crowd changed** (different `--n`, brief or persona model). Expected: no reuse of results from
   another crowd; the resume key includes the crowd hash. Tested in Task 6.
3. **Cells with no usable answers** (all simulated answers unreadable, or a cell no real respondent saw). Expected:
   the cell is left out of every average and counted in the report, with no division by zero. Tested in Task 7.
4. **A provider failing mid-run** (429, timeouts, a dead local server). Expected: the SDK retries, then a failed call
   is written as an `error` line, the run carries on, and the next run retries only the errors. Tested in Task 6.
5. **Missing or partial downloads.** Expected: `prepare` stops with a message that names the missing file or column,
   before writing anything. Tested in Task 1.

---

## File map

| File | Responsibility |
|------|----------------|
| `backend/bench/__init__.py`, `backend/bench/twin2k/__init__.py` | packages |
| `backend/bench/twin2k/__main__.py` | argparse CLI dispatching to the modules below |
| `backend/bench/twin2k/README.md` | files to download, commands, attribution |
| `backend/bench/twin2k/layout.py` | the dataset's question IDs and column names, found by inspecting the files |
| `backend/bench/twin2k/data.py` | load the catalogue and CSVs into `Product`, `Cell`, `Experiment` |
| `backend/bench/twin2k/split.py` | sealed/development split, `prepare` |
| `backend/bench/twin2k/stats.py` | MAE, bias, slope, correlation, bootstraps, floor, retest |
| `backend/bench/twin2k/prompts.py` | question text, messages per condition, answer parsing, prompt hash |
| `backend/bench/twin2k/setups.py` | named model setups, the `env` setup, fingerprint |
| `backend/bench/twin2k/crowd.py` | `personas`: build and freeze the crowd |
| `backend/bench/twin2k/runner.py` | `run`: assignments, calls, resume, cost cap, sealed rules |
| `backend/bench/twin2k/check.py` | `check`: the pipeline check against a local SimSend |
| `backend/bench/twin2k/report.py` | `report`: Markdown report |
| `backend/bench/twin2k/brief.md`, `check_brief.md` | the benchmark brief, the check brief template |
| `backend/bench/setups.example.json` | example setups (local Ollama, Mistral production) |
| `backend/app/services/zep_tools.py` | modify: report interview prefix becomes module constant `REPORT_INTERVIEW_PROMPT_PREFIX` |
| `.gitignore` | add `backend/bench/data/`, `backend/bench/setups.json` |
| `backend/tests/bench_twin2k/` | tests, with a small hand-made fixture in `fixtures/` |

---

### Task 1: Scaffold, data layout and loading

**Files:**
- Create: `backend/bench/__init__.py`, `backend/bench/twin2k/__init__.py`, `backend/bench/twin2k/README.md`,
  `backend/bench/twin2k/layout.py`, `backend/bench/twin2k/data.py`
- Create: `backend/tests/bench_twin2k/__init__.py`, `backend/tests/bench_twin2k/fixtures/` (catalogue JSON, wave 1–3
  and wave 4 CSVs, same layout as the real files, about 30 respondents and 3 products)
- Create: `backend/tests/bench_twin2k/test_data.py`
- Modify: `.gitignore`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) Product(id: str, name: str, regular_price: float)`
  - `@dataclass(frozen=True) Cell(product_id: str, price_index: int, price: float, wave: str, yes: int, no: int)`,
    with `wave` in `"w1_3"` / `"w4"`, `price_index` 0..10 (0% to 200% in 20% steps), and property
    `share -> float | None` (None when `yes + no == 0`)
  - `@dataclass(frozen=True) Arm(experiment: str, condition: str, question_text: str, options: tuple[str, ...], counts: dict[str, int] | None, values: tuple[float, ...] | None)`
    (`counts` for choice questions, `values` for numeric ones)
  - `@dataclass(frozen=True) Experiment(id: str, kind: str, arms: tuple[Arm, ...])`, with `kind` in `"choice"` / `"numeric"`
  - `load(data_dir: Path) -> Dataset`, where `Dataset` has `products: list[Product]`, `cells: list[Cell]`,
    `experiments: list[Experiment]`, `pricing_question: str` (the survey's wording, with `{product}` and `{price}`
    slots)
  - `class DataError(Exception)`

- **Confirmed layout (controller, 2026-12-17; binding).** The pricing layout is already worked out. See the spec's
  "Where the pricing data really is". Pricing is read only from `raw/wave_3_labels_anonymized.csv` and
  `raw/wave_4_labels_anonymized.csv` under the data dir. Each file has 3 header rows: column names, question text, and
  ImportId. Join them on `TWIN_ID`. Never read `QID9_*` from the cleaned CSVs: they follow display order. Product
  names come from the catalogue's `QID9_n` text, and loop = respondent `TWIN_ID` 1's n-th `randDollarsString`
  entry (check that its price equals the catalogue's, or raise `DataError`). The regular price is the 6th of the
  loop's 11 sorted distinct prices, and `price_index` is the position in that sorted list (0..10); raise `DataError`
  if a loop does not have exactly 11. The experiments still come from the cleaned CSVs. Expected on the real files:
  40 products, 440 cells per wave, `PRICING_IN_WAVE4 = True`, and 79 respondents left out.
- [ ] **Step 1: Inspect the real files.** The owner downloads them first (see README, written in Step 3). Open
  `question_catalog.json`, `wave1_3_response_label.csv` and `wave4_response_label.csv`, and record in `layout.py`, as
  module constants with a one-line comment each:
  - the pricing study's question IDs, and how the shown price is stored per respondent and product;
  - product names and regular prices;
  - the question IDs, conditions and option labels for framing, absolute vs relative savings, anchoring (2 items)
    and WTA/WTP;
  - the exact purchase wording.

  Check that wave 4 holds the pricing questions; record the answer in `PRICING_IN_WAVE4: bool`. If the layout
  contradicts the spec (for example, not one price per person per product), stop and report back before going on.
- [ ] **Step 2: Write the fixture and failing tests** in `test_data.py`:
  - `test_load_builds_cells_per_product_price_and_wave`: from the fixture, `cells` has the expected count, and each
    fixture cell's `yes`, `no` and `share` equal hand-counted values.
  - `test_cell_share_is_none_without_answers`.
  - `test_products_have_names_and_regular_prices`.
  - `test_experiments_have_arms_with_counts_or_values`: one choice and one numeric experiment from the fixture.
  - `test_missing_file_names_the_file`: an empty dir raises `DataError`, whose message contains
    `question_catalog.json`.
  - `test_missing_column_names_the_column`: a fixture copy without one pricing column raises `DataError` naming it.
  - `test_health_scales_never_read`: monkeypatch `csv.DictReader` to record the field names accessed, and assert
    none matches a depression or anxiety ID from `layout.py`. Alternatively, assert that `data.py` only reads the IDs
    listed in `layout.py`'s used-question tuple.
- [ ] **Step 3: Implement `data.load`** with `csv` and `json`. Also write the README: the exact file list with paths
  inside the HF repo, where to put them, the attribution line, and a command list (filled in as tasks land). Add the
  two `.gitignore` lines.
- [ ] **Step 4: Run** `~/.cache/uv-tool/bin/uv run pytest tests/bench_twin2k/test_data.py -v`. Expected: all pass.
- [ ] **Step 5: Commit** `feat(bench): read Twin-2K-500 pricing cells and experiments`.

### Task 2: Split, reference points and `prepare`

**Files:**
- Create: `backend/bench/twin2k/split.py`, `backend/bench/twin2k/stats.py` (reference-point part),
  `backend/bench/twin2k/__main__.py`
- Test: `backend/tests/bench_twin2k/test_split.py`, `backend/tests/bench_twin2k/test_stats_reference.py`

**Interfaces:**
- Consumes: `data.load`, `Dataset`, `Cell`.
- Produces:
  - `split_products(product_ids: list[str], n_sealed: int = 12, salt: str = "twin2k-2026-12-17") -> tuple[list[str], list[str]]`,
    returning `(development, sealed)`. Sealed means the `n_sealed` smallest `sha256(salt + id)` hex digests.
  - `prepare(data_dir: Path, out_dir: Path) -> dict`: writes `out_dir/cells.json` (products, cells, experiments,
    the pricing wording) and, only if it is absent, `backend/bench/twin2k/sealed.json` (a sorted list of product
    IDs). It returns and prints the counts: respondents, products, cells per wave, minimum, median and maximum
    answers per cell, and development/sealed sizes.
  - `mae(pairs: list[tuple[float, float]]) -> float`
  - `retest_mae(cells: list[Cell]) -> float | None`: w1_3 against w4 on matching cells, or None when
    `PRICING_IN_WAVE4` is false.
  - `sample_floor(real: list[Cell], n_sim_per_cell: dict[tuple[str, int], int], b: int = 2000, seed: int = 20261217) -> float`.
    For each draw and each cell with real share p, it takes |Bin(n_sim, p)/n_sim − Bin(n_real, p)/n_real| and
    averages over cells, then averages over draws. Binomial draws use `random.Random(seed)`; summing Bernoulli
    draws is fine at these sizes.

- [ ] **Step 1: Write failing tests:**
  - `test_split_is_stable_and_sized`: the same input gives the same output, 12 sealed, and 40 IDs in total split
    28/12.
  - `test_split_independent_of_order`: shuffled input gives the same sets.
  - `test_prepare_never_rewrites_sealed_file`: a pre-existing `sealed.json` with different content is kept byte
    for byte.
  - `test_prepare_counts`: on the fixture, the returned counts match hand counts.
  - `test_mae_known_values`: `mae([(0.2, 0.5), (0.4, 0.4)]) == 0.15`.
  - `test_retest_none_without_wave4`.
  - `test_floor_shrinks_with_bigger_samples`: the floor at n_sim = 400 is below the floor at n_sim = 20, and
    repeated calls with the same seed are equal.
- [ ] **Step 2: Run them**, expecting them to fail on import.
- [ ] **Step 3: Implement.** Add the `prepare` subcommand (`--data-dir`, default `bench/data/twin2k`) to
  `__main__.py`.
- [ ] **Step 4: Run** `uv run pytest tests/bench_twin2k -v`. All pass. Then, on the real files, run
  `uv run python -m bench.twin2k prepare`: expect about 185 answers per cell per wave, and 28/12 products. Paste the
  printed counts into the commit message body.
- [ ] **Step 5: Commit** `feat(bench): product split, reference points and prepare` together with
  `backend/bench/twin2k/sealed.json`.

### Task 3: Prompts that match SimSend's interviews

**Files:**
- Modify: `backend/app/services/zep_tools.py` (move the prefix built inside `interview_agents` to a module-level
  `REPORT_INTERVIEW_PROMPT_PREFIX`, byte for byte, and use it there)
- Create: `backend/bench/twin2k/prompts.py`
- Test: `backend/tests/bench_twin2k/test_prompts.py`, plus one test in `backend/tests/test_services_misc.py`

**Interfaces:**
- Consumes: `OasisProfileGenerator` (`_get_system_prompt`, `_build_individual_persona_prompt`), `oasis` `UserInfo`,
  `app.api.simulation.optimize_interview_prompt`, `REPORT_INTERVIEW_PROMPT_PREFIX`.
- Produces:
  - `pricing_question(wording: str, product: Product, price: float) -> str`
  - `experiment_question(arm: Arm) -> str`
  - `answer_line(options: tuple[str, ...]) -> str`: `"Start your answer with Yes or No."` for yes/no questions,
    otherwise `"Start your answer with one of: <options joined by ' / '>."`
  - `interview_text(question: str, options: tuple[str, ...]) -> str`: `REPORT_INTERVIEW_PROMPT_PREFIX + "1. " + question + "\n" + answer_line(options)`
  - `persona_messages(profile: dict, platform: str, user_text: str) -> list[dict]`. `profile` is the Reddit-format
    dict (`OasisAgentProfile.to_reddit_format()`, which is also what `GET /api/simulation/<id>/profiles?platform=reddit`
    returns). It builds a `UserInfo` as OASIS's `generate_reddit_agent_graph` /
    `generate_twitter_agent_graph` do (Twitter: `user_profile` = bio + " " + persona, as `_save_twitter_csv` does;
    Reddit: persona plus mbti, gender, age and country). It returns the message list OASIS's `perform_interview`
    sends for an agent with no history.
  - `faceless_messages(user_text: str) -> list[dict]`: system message `"You are an adult living in the United States."`
  - `direct_messages(product: Product, price: float) -> list[dict]`: one user message,
    `"What percentage of US adults would buy {name} at ${price:.2f} (regular price ${regular:.2f})? Answer with a number."`
  - `parse_choice(reply: str, options: tuple[str, ...]) -> str | None`, `parse_percent(reply: str) -> float | None`
    (0–100 only)
  - `prompt_hash() -> str`: sha256 over `_get_system_prompt(True)`, the result of
    `_build_individual_persona_prompt("Name", "Type", "Summary", {}, "Context")`, and
    `REPORT_INTERVIEW_PROMPT_PREFIX`. Build the generator with a dummy key.

- [ ] **Step 1: Write failing tests:**
  - In `test_services_misc.py`, `test_report_interview_prefix_is_module_constant`: the constant starts with
    `"You are being interviewed."` and ends with `"\n\n"`.
  - `test_persona_messages_match_oasis_interview[twitter|reddit]`: build a real `SocialAgent` from the same profile.
    Set a dummy `OPENAI_API_KEY`, and monkeypatch `_aget_model_response` to raise an exception carrying
    `openai_messages`. Call `perform_interview(user_text)` and catch the exception. The captured messages must equal
    `persona_messages(...)`.
  - `test_parse_choice` (parametrized): `"Yes."` gives Yes; `"Question 1: **No**, I…"` gives No; `"yes, definitely"`
    gives Yes; `"I would buy it"` gives Yes; `"I would not buy it"` gives No; `"I haven't seen this product"` gives
    None; `"Maybe"` gives None. Option labels are matched case-insensitively at the start.
  - `test_parse_percent`: `"About 35%"` gives 35.0; `"35"` gives 35.0; `"between 30 and 40"` gives None;
    `"150%"` gives None.
  - `test_prompt_hash_changes_with_prefix`: monkeypatching the constant changes the hash.
- [ ] **Step 2: Run them** and see them fail.
- [ ] **Step 3: Implement.** In `zep_tools.py`, only the constant moves; the text doesn't change.
- [ ] **Step 4: Run** `uv run pytest -q`. The whole backend suite passes, the new tests included.
- [ ] **Step 5: Commit** `feat(bench): interview prompts matching SimSend's report interviews`.

### Task 4: Model setups

**Files:**
- Create: `backend/bench/twin2k/setups.py`, `backend/bench/setups.example.json`
- Test: `backend/tests/bench_twin2k/test_setups.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) Model(base_url: str, model: str, key_env: str, price_in: float | None, price_out: float | None)`,
    with prices in EUR per million tokens
  - `@dataclass(frozen=True) Setup(name: str, persona: Model, twitter: Model, reddit: Model, concurrency: int = 8)`
  - `load_setup(name: str, path: Path = Path("bench/setups.json")) -> Setup`. `"env"` is built from the environment
    (and `.env`) exactly as the app resolves it: persona = `LLM_*`; Twitter = `SWARM_LLM_*` falling back to `LLM_*`;
    Reddit = `LLM_BOOST_*` when `LLM_BOOST_API_KEY` is set, else the same as Twitter. Prices are None.
  - `fingerprint(setup: Setup) -> str`: sha256 of the three (base_url, model) pairs. Names and prices are excluded.
  - `api_key(model: Model) -> str`: raises a clear error naming `key_env` when it isn't set.
- The example file has a `local` setup (Ollama, `http://localhost:11434/v1`, one model for all three roles,
  concurrency 1, prices 0) and a `mistral-prod` setup (`mistral-medium-latest` for persona, `mistral-small-latest`
  for Twitter and Reddit, `https://api.mistral.ai/v1`, key env `LLM_API_KEY`). Its prices are null, with a
  top-level `"_note"` asking the owner to fill them from Mistral's price page.

- [ ] **Step 1: Write failing tests:**
  - `test_env_setup_without_boost_uses_swarm_for_reddit`
  - `test_env_setup_with_boost_uses_boost_for_reddit`
  - `test_env_setup_falls_back_to_llm_without_swarm`
  - `test_fingerprint_ignores_name_and_prices`
  - `test_missing_key_names_env_var`
  - `test_unknown_setup_lists_known_names`
- [ ] **Step 2: Run them** and see them fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/bench_twin2k/test_setups.py -v`. All pass.
- [ ] **Step 5: Commit** `feat(bench): named model setups with the app's own lane rules`.

### Task 5: The frozen crowd (`personas`)

**Files:**
- Create: `backend/bench/twin2k/crowd.py`, `backend/bench/twin2k/brief.md`
- Test: `backend/tests/bench_twin2k/test_crowd.py`

**Interfaces:**
- Consumes: `OntologyGenerator`, `LLMClient`, `GraphBuilderService` (`create_graph`, `set_ontology`,
  `add_text_batches`, `wait_for_episodes`), `TextProcessor.split_text(text, 500, overlap=50)`,
  `ZepEntityReader.filter_defined_entities(graph_id, None, True)`,
  `OasisProfileGenerator(api_key, base_url, model_name, graph_id=..., entity_kinds=entity_kinds_from_ontology(ontology))`
  and its `_is_individual_entity` and `generate_profile_from_entity`; `Setup`.
- Produces:
  - `crowd_hash(brief_text: str, setup: Setup, n: int) -> str`: sha256 of the brief, the persona model's
    (base_url, model), and n; first 16 hex characters.
  - `build_crowd(setup: Setup, n: int = 300, brief_path: Path = ..., out_dir: Path = ..., services: CrowdServices | None = None) -> Path`.
    It writes `out_dir/personas-<hash>.jsonl` (one line per persona: `persona_id`, `entity_uuid`, `entity_name`,
    `entity_type`, and `profile` = `OasisAgentProfile.to_reddit_format()`), plus `out_dir/personas-<hash>.meta.json`
    (ontology, graph_id, entities kept and dropped with type and kind, counts by age band, gender and country, and
    the date). If the file exists, it returns it without building.
  - `CrowdServices`: a small dataclass holding factories for the services above, so tests inject fakes.
  - `load_crowd(path: Path) -> list[dict]`
- The brief (`brief.md`) describes a US online grocery and household-goods shop and its customer segments, in plain
  sentences, with no product named. Write it to the spec's description, about 200–300 words.

- [ ] **Step 1: Write failing tests** with fake services: an ontology with 6 individual and 2 organization types,
  and entities to match.
  - `test_keeps_only_individual_entities`: the dropped list in meta holds the 2 organizations.
  - `test_stops_below_five_consumer_entities`: 4 individuals raise an error that says how many were found.
  - `test_round_robin_reaches_n_evenly`: with N = 300 and 6 entities, each has 50 personas, and the persona IDs run
    0..299.
  - `test_existing_crowd_is_reused`: a second call makes no service calls.
  - `test_hash_changes_with_brief_model_or_n`.
  - `test_meta_has_demographic_counts`.
- [ ] **Step 2: Run them** and see them fail.
- [ ] **Step 3: Implement.** Generate personas concurrently up to `setup.concurrency` (threads; the generator is
  synchronous). Write lines as they finish, then sort by `persona_id` once complete. Add the `personas` subcommand
  (`--setup`, `--n`).
- [ ] **Step 4: Run** `uv run pytest tests/bench_twin2k/test_crowd.py -v`. All pass.
- [ ] **Step 5: Commit** `feat(bench): frozen crowd from SimSend's own persona maker`.

### Task 6: Running conditions (`run`)

**Files:**
- Create: `backend/bench/twin2k/runner.py`
- Test: `backend/tests/bench_twin2k/test_runner.py`

**Interfaces:**
- Consumes: `cells.json`, `sealed.json`, `load_crowd`, the `prompts` functions, `Setup`, `api_key`, `fingerprint`,
  `prompt_hash`.
- Produces:
  - `price_indices(persona_id: int, product_pos: int, k: int = 3) -> list[int]`:
    `[(3 * persona_id + j + 7 * product_pos) % 11 for j in range(k)]`. `product_pos` is the product's index in the
    sorted product list.
  - `platform_for(persona_id: int, key: str) -> str`: `"twitter"` if `sha256(f"{persona_id}:{key}")` is even,
    else `"reddit"`.
  - `experiment_arm_for(persona_id: int, experiment: Experiment) -> Arm`: picked the same way, by hash modulo the
    number of arms.
  - `CONDITIONS: dict[str, Callable[[Dataset, list[dict], list[str], Setup], list[Call]]]`, with entries `crowd`,
    `faceless` and `direct`. This is the spec's predictor interface: option A's real-person twins later add one
    entry.
  - `plan_calls(condition: str, dataset, crowd, products: list[str]) -> list[Call]` looks the condition up in
    `CONDITIONS`. `Call` holds `key` (the resume
    key), `messages`, `model_role` (`"twitter"` / `"reddit"`) and metadata (cell or experiment, `persona_id`,
    platform). `crowd` and `faceless` give 40 products × 3 prices per persona, plus one arm per experiment per
    persona. `faceless` uses persona IDs only for assignment and always uses the Twitter model. `direct` gives one
    call per cell (development or sealed products) on the Twitter model, plus a second set on the Reddit model when
    its fingerprint pair differs.
  - `estimate_cost(calls, setup) -> float | None`: characters / 4 input; 100 output tokens (300 for `direct`).
    Returns None if any price is None.
  - `async run(condition: str, setups: list[Setup], sealed: bool, max_cost: float, yes: bool, run_dir: Path, client_factory=None) -> str`
    returns the run ID. It writes one JSON line per call to `run_dir/<run-id>.jsonl` with: `condition`, `setup`,
    `fingerprint`, `crowd_hash`, `prompt_hash`, `persona_id`, `product_id`, `price_index` or `experiment` and `arm`,
    `platform`, `requested_model`, `returned_model` (from `response.model`), `date`, `answer`, `raw`, tokens if
    returned, and `status` (`ok` / `unreadable` / `error`).
- Rules:
  - Resume skips a key that already has an `ok` or `unreadable` line in any run file of the same (condition,
    fingerprint, crowd_hash, prompt_hash). `error` lines are retried.
  - Without `--sealed`, only development products are run. With `--sealed`, only sealed products are run, and the run
    is refused if a sealed run of the same (condition, fingerprint, prompt_hash) already exists.
  - Without `--yes`, it stops before any call when the estimate is above `max_cost` or unknown, printing the estimate
    and the call count.
  - Each setup's concurrency is capped with an `asyncio.Semaphore`. Use `openai.AsyncOpenAI` with the SDK's default
    retries, and no temperature or `max_tokens` (matching OASIS's camel defaults).

- [ ] **Step 1: Write failing tests** with a fake client factory that returns scripted replies:
  - `test_price_indices_cover_all_points_evenly`: over 11 consecutive persona IDs, each price index appears 3 times
    per product.
  - `test_platform_split_is_roughly_even_and_stable`
  - `test_resume_skips_done_and_retries_errors`
  - `test_resume_ignores_other_crowd`: a different crowd hash means nothing is skipped.
  - `test_failed_call_written_as_error_and_run_continues`: the fake raises on one call, and the other lines are `ok`.
  - `test_sealed_requires_flag_and_runs_once`
  - `test_dev_run_never_touches_sealed_products`
  - `test_cost_stop_without_yes` and `test_unknown_price_needs_yes`
  - `test_records_returned_model_name`
  - `test_direct_on_both_models_when_they_differ`
- [ ] **Step 2: Run them** and see them fail.
- [ ] **Step 3: Implement.** Add the `run` subcommand (`--condition`, `--setup` (repeatable), `--sealed`,
  `--max-cost`, `--yes`).
- [ ] **Step 4: Run** `uv run pytest tests/bench_twin2k/test_runner.py -v`. All pass.
- [ ] **Step 5: Commit** `feat(bench): resumable, cost-capped runs with sealed rules`.

### Task 7: Scoring and the report

**Files:**
- Modify: `backend/bench/twin2k/stats.py` (scoring part)
- Create: `backend/bench/twin2k/report.py`
- Test: `backend/tests/bench_twin2k/test_stats_scoring.py`, `backend/tests/bench_twin2k/test_report.py`

**Interfaces:**
- Consumes: run files, `cells.json`, the crowd meta, `mae`, `retest_mae`, `sample_floor`.
- Produces:
  - `sim_cells(lines, condition) -> dict[(product_id, price_index), tuple[int, int, int]]`, giving
    (yes, no, unreadable).
  - `score_pricing(real: list[Cell], sim: dict, products: list[str]) -> dict`, with keys `mae`, `bias`
    (mean sim − real), `slope_ratio`, `mean_curve_corr`, `cells_used`, `cells_skipped` and `unreadable_rate`.
    Slope: least squares of share on price fraction (0.0..2.0), per product. Correlation: Pearson over the 11
    points, per product, then averaged. Cells without real or simulated answers are skipped and counted.
  - `bootstrap_diff(real, lines_a: list[dict], lines_b: list[dict], products, entity_of: dict[int, str] | None, b=2000, seed=20261217) -> tuple[float, float, float]`
    returns (diff, low, high), where diff = MAE(a) − MAE(b), with a 95% percentile interval. It takes run lines, not
    cell counts, so it can rebuild cells per draw. Each draw resamples products with replacement. When `entity_of`
    (persona_id to entity) is given, it also resamples entities and rebuilds side a's cell counts from the drawn
    entities' personas, weighting each persona by how many times its entity was drawn.
  - `experiment_effects(dataset, lines, condition) -> list[dict]`: per experiment, the real effect, the simulated
    effect, whether the direction matches, and the size ratio. Choice experiments use the difference in the share
    choosing the first option between arms. Numeric ones use the difference in means (anchoring: high minus low;
    WTA/WTP: WTA minus WTP).
  - `build_report(run_ids: list[str], run_dir: Path, out_dir: Path) -> Path` writes
    `out_dir/<date>-<setup>.md`. Sections:
    - the setups, models and dates, and a flag where `returned_model` differs between runs or from
      `requested_model`;
    - the crowd: entities kept and dropped, and demographics against the real sample;
    - pricing per condition, development and sealed separately, with retest and floor as reference lines;
    - the verdict, only for a sealed `crowd` + `direct` pair of the same setup: `crowd` "adds value" if its MAE is
      lower and the `bootstrap_diff` interval excludes 0;
    - side results (`faceless`, experiments, check if present);
    - unreadable rates;
    - an empty `_What this means (owner):_` paragraph;
    - the attribution line.

- [ ] **Step 1: Write failing tests:**
  - `test_score_pricing_known_values` on a 2-product fixture: MAE, bias and slope ratio by hand.
  - `test_cells_without_answers_skipped_and_counted`
  - `test_bootstrap_diff_identical_sides_centres_on_zero`
  - `test_bootstrap_diff_clear_difference_excludes_zero`
  - `test_entity_resampling_widens_interval`: 6 entities whose personas answer identically within each entity, and
    an interval at least as wide as without entity resampling.
  - `test_experiment_effect_direction`
  - `test_report_sections_and_attribution`: a report from fake run files contains each section heading, the
    attribution, and no verdict for development-only runs.
  - `test_report_flags_model_name_change`
- [ ] **Step 2: Run them** and see them fail.
- [ ] **Step 3: Implement.** Add the `report` subcommand (`--run`, repeatable; the default is the latest run of
  each condition).
- [ ] **Step 4: Run** `uv run pytest tests/bench_twin2k -v`. All pass.
- [ ] **Step 5: Commit** `feat(bench): pricing score, bootstrap verdict and Markdown report`.

### Task 8: The pipeline check (`check`)

**Files:**
- Create: `backend/bench/twin2k/check.py`, `backend/bench/twin2k/check_brief.md`
- Test: `backend/tests/bench_twin2k/test_check.py`

**Interfaces:**
- Consumes: development products from `sealed.json` and `cells.json`, `interview_text`, `optimize_interview_prompt`,
  `persona_messages`, `parse_choice`, `Setup`, the run-file writer from Task 6.
- Produces:
  - `check_products(dev_ids: list[str], n: int = 5) -> list[str]`: the first n development IDs in split-hash order.
  - `async run_check(base_url: str, setup: Setup, run_dir: Path, rounds: int = 10, http=None, client_factory=None) -> str`
    returns a run ID. Its lines have condition `check-after` / `check-before`, plus `sim_id` and `agent_id`.
  - `shift(lines) -> dict` with `diff` (after − before buy share), `low`, `high` (bootstrap over paired answers,
    B = 2000, seed 20261217), `n_pairs`, and `counts` (true when `low > 0` or `high < 0`, and |diff| ≥ 0.05).
- Flow per product, against SimSend's API, with header `X-SimSend-Client: 1` on every request:
  1. `POST /api/graph/ontology/generate` (multipart: `files` = the rendered `check_brief.md` as `brief.md`,
     `simulation_requirement`, `project_name`).
  2. `POST /api/graph/build` `{project_id}`, then poll `GET /api/graph/task/<task_id>` until it is completed.
  3. `POST /api/simulation/create` `{project_id}`, then `POST /api/simulation/prepare` `{simulation_id}`, and poll
     `POST /api/simulation/prepare/status` until it is ready.
  4. `POST /api/simulation/start` `{simulation_id, platform: "parallel", max_rounds: rounds}`, and poll
     `GET /api/simulation/<id>/run-status` until it is completed.
  5. `GET /api/simulation/<id>/profiles?platform=reddit`. Individuals are the agents whose gender is `male` or
     `female`. These Reddit-format profiles feed `persona_messages` for both platforms.
  6. Each individual gets one seeded price index (`price_indices(agent_id, product_pos, 1)`) and one platform
     (`platform_for`).
  7. After the rounds: `POST /api/simulation/interview/batch`
     `{simulation_id, interviews: [{agent_id, prompt: interview_text(...), platform}]}`.
  8. Before the rounds, on the same agents: `persona_messages` built from the agent's profile on that platform, with
     user text `optimize_interview_prompt(interview_text(...))`, sent to that platform's model.
  9. `POST /api/simulation/close-env`.

  Read response field names from the endpoint docstrings in `backend/app/api/`. The flow is resumable per product:
  a product with finished lines is skipped. It refuses a non-local `base_url` before any request.

- [ ] **Step 1: Write failing tests** with a fake HTTP layer that scripts the endpoint replies, and a fake model:
  - `test_refuses_non_local_base_url`
  - `test_only_individuals_are_interviewed`
  - `test_both_sides_get_identical_prompt_text`: the after-side batch prompt (as the server would prefix it) equals
    the before-side user message.
  - `test_shift_counts_rule`: a 10-point shift with a tight interval counts; a 3-point shift doesn't; an interval
    crossing 0 doesn't.
  - `test_resume_skips_finished_product`
- [ ] **Step 2: Run them** and see them fail.
- [ ] **Step 3: Implement** with `urllib.request` (no new dependency), polling every 5 s with a 30-minute cap per
  stage. Add the `check` subcommand (`--base-url`, default `http://localhost:5001`; `--setup`; `--rounds`, default 10).
  The report from Task 7 picks up `check-*` lines.
- [ ] **Step 4: Run** `uv run pytest tests/bench_twin2k -v`. All pass.
- [ ] **Step 5: Commit** `feat(bench): rounds-vs-no-rounds check against a local SimSend`.

### Task 9: End to end, and the how-to

**Files:**
- Create: `backend/tests/bench_twin2k/test_end_to_end.py`
- Modify: `backend/bench/twin2k/README.md`

- [ ] **Step 1: Write a failing end-to-end test.** On the fixture data, with fake services and a fake model:
  `prepare`, then `personas`, then `run` for each of `crowd`, `faceless` and `direct` (development), then `run
  --sealed` for `crowd` and `direct`, then `report`. Assert that:
  - the report file exists and contains a verdict section;
  - a second `run` makes no model calls;
  - the whole flow goes through `__main__`'s argument parsing, not just the functions.
- [ ] **Step 2: Run** it, and fix wiring until it passes.
- [ ] **Step 3: Finish the README.** Give the order of commands for the owner, with a quote-free command for each,
  in this order:
  1. download the files;
  2. `prepare`;
  3. a quick local check with the `local` setup and `--n 20`;
  4. the full development run on `mistral-prod`;
  5. the sealed run (once);
  6. `check` with a local Docker SimSend;
  7. `report`.

  Also give the expected cost per step, confirming the server's models with
  `grep -E ^LLM_MODEL_NAME\|^SWARM_LLM_MODEL_NAME\|^LLM_BOOST_MODEL_NAME /opt/SimSend/.env`, and the attribution.
- [ ] **Step 4: Run** `uv run pytest -q`. The whole backend suite passes.
- [ ] **Step 5: Commit** `test(bench): end-to-end run on fixture data; README how-to`.

---

## After the plan

The owner runs the README steps with real data and keys. Nothing in this plan changes what customers see, apart from
the no-behaviour-change refactor of the interview prefix. The accuracy note stays a sketch in the spec until the
owner has read the report.
