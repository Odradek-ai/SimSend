# Twin-2K-500 benchmark for SimSend's simulated customers

Date: 2026-12-17. Status: draft, for the owner to approve.

## Why

SimSend's feedback side builds simulated customers from a brief and reports how they react. Today nothing checks
those reactions against real people, so a report is "AI says so". The owner wants two things from real data:

1. **Know how accurate the simulated customers are** compared with real people.
2. **Ground the report** in real data rather than AI alone.

For (2) the owner chose, of three options, to **have the report state its own measured accuracy** (option C).
Seeding agents from real people (option A) waits until there is data from outside the US, since SimSend is EU-first.
Citing real figures inside the report (option B) was not chosen.

So this project is: a benchmark that scores SimSend's simulated customers against real people's answers. The owner
reads its results first. **Nothing appears in the product until then**, whether or not the simulation beats asking the
model directly. A short accuracy note in reports is sketched at the end as the likely next step, to be decided and
built only after the results are in.

The A/B side has the same kind of harness (`ab-test-advisor`, `docs/superpowers/specs/2026-12-09-upworthy-benchmark-design.md`).
This design follows its habits (sealed data, named model setups, cost cap, resume) but is **written fresh in this
repo, not copied**: SimSend is AGPL and the A/B code stays private.

## Goals

- Score **the crowd SimSend would build**, made by SimSend's own persona maker
  (`backend/app/services/oasis_profile_generator.py`) and asked questions the way SimSend's interviews ask them,
  against the real crowd's answers.
- Put that score next to two reference points: **asking the model directly** ("what share would buy?"), which shows
  whether simulating adds anything, and **the best score possible** given the sample sizes and real people's own
  inconsistency.
- Check, on a few full pipeline runs, whether the **social rounds** move the answers.
- Produce a report the owner can read and decide from, including whether and how to show accuracy in the product.
- Be rerunnable after a prompt or model change, resumable after a crash, and never pay twice for the same call.
- Leave room for option A later: a "predictor" is anything that takes a question and returns answers, so real-person
  twins can be scored by the same harness when that project comes.

## Non-goals

- No individual-level "digital twin" scoring now. That fits option A, not today's invented personas.
- No seeding of agents from real people and no real figures quoted inside reports (options A and B).
- Nothing shown to customers: no accuracy note in reports in this project (see "Later: the accuracy note").
- No change to how simulations, personas or interviews work in the product. The one product change is moving the
  report's interview prefix to a module-level constant, which changes no behaviour.
- No calls to production (simsend.pro): it is a shared box with real accounts and token charging.
- No training or fine-tuning.
- No claim about the EU, B2B, or any customer's own market. The data is US adults and grocery or household products.

## Anti-goals (failure even if it runs)

- **A verdict the benchmark didn't earn.** The verdict comes only from a run on sealed questions with the
  production setup, read before any tuning on development results.
- **Tuning on the sealed set.** Sealed products are split off once and the harness refuses to run them without an
  explicit flag. Sealed runs are logged. They are run to produce a score to publish, never while changing prompts.
- **Surprise bills.** Every run prints its estimated cost first and stops above a cap unless told to go on.
- **Health data in the loop.** The depression and anxiety scales (and other personality scales) are not used.

## The data

**Twin-2K-500** (Toubia et al., 2025; Hugging Face `LLM-Digital-Twin/Twin-2K-500`; licence **CC BY 4.0**, so
commercial use is allowed with attribution). 2,058 US adults, recruited on Prolific to match the US population by
age, sex and ethnicity, answered about 500 questions over four waves between January and February 2025. Wave 4
repeated 88 questions about two weeks later.

- The owner downloads the files by hand into `backend/bench/data/twin2k/` (ignored by git, about 56 MB in all).
  `backend/bench/twin2k/README.md` lists exactly which files are needed: the question catalogue, the wave 1–3
  and wave 4 answer CSVs (label versions), and the raw wave 3 and wave 4 label exports (for pricing, see below). The harness reads them with the standard `csv` and `json` modules. They are
  data, and nothing in them is executed.
- Only **answer distributions across the crowd** are used. No respondent's profile is shown to a model.
- The `full_persona` files are not used. Their text mixes in wave 4 answers.

### Questions used

1. **Pricing study (the headline).** 40 grocery and household products (regular prices $0.88 to $29.99). Each person
   answered "Would you or would you not purchase the product?" for each product at one price, from 0% to 200% of the
   regular price in 20% steps (11 price points). This is the closest thing in the data to what SimSend's customers
   ask. A **cell** is one product at one price point. The real share for a cell is the share of the people shown that
   price who said they would buy.
2. **Consumer-style experiments (secondary, exploratory).** Between-subject experiments where a crowd-level effect
   can be compared: framing, absolute vs relative savings, anchoring and adjustment (2 items), and WTA/WTP (the Thaler
   problem). For each, the real effect is the difference between the conditions. The question is whether the
   simulated crowd shows the same direction and a similar size.

Before anything else, `prepare` must confirm how prices were given out (one random price per person per product, as
the paper describes) and print the number of real answers per cell. Expect about 185 per cell in each wave.

**Where the pricing data really is (checked on the real files, 2026-12-17).** The cleaned CSVs cannot be used for
pricing: their `QID9_1`…`QID9_40` columns follow each person's own display order, so `QID9_1` is a different product
for different people, and the shown price is not stored. Pricing is read from the raw survey exports instead
(`raw_data/wave_3_labels_anonymized.csv` and `raw_data/wave_4_labels_anonymized.csv`, about 25 MB together):

- `randDollarsString` holds each person's 40 prices as `<loop>:$<price>` entries (`$0 (product is free)` for 0%), in
  the order that person saw them. Each loop number is one product. Its 11 distinct prices across people are the 11
  price points, and the middle one (the 6th, 100%) is the regular price.
- Wave 3 answers are in `<loop>_choice questions`, by loop number. Wave 4 answers are in `<k>_Q295`, by display
  position: the k-th entry of that person's `randDollarsString` names the product and price. Each person saw the same
  price for each product in both waves, so the retest compares the same people at the same prices. On these files,
  the same person gives the same answer in both waves 84% of the time.
- People whose `randDollarsString` does not hold exactly 40 entries with 40 different loop numbers (79 of 2,058,
  probably from page refreshes) are left out of the pricing study in both waves.
- Product names come from the catalogue: `QID9_n`'s text is respondent 1's n-th product, so loop = respondent 1's
  n-th `randDollarsString` entry. All 40 map uniquely, and respondent 1's prices equal the catalogue's for all 40.

Answers per cell on the real files: 146 minimum, 188 median, 224 maximum, before leaving out the 79.

### Split

- The 40 products are split once by a seeded hash: **12 sealed, 28 development**. The sealed list is written to
  `backend/bench/twin2k/sealed.json` and committed, so the split never changes. If that file exists the split is read,
  never redone.
- The experiments are too few to split. They are development-only and never feed the accuracy note.

## What gets compared

All conditions answer the same questions in the survey's own wording and answer options (from the question
catalogue), with one added line asking for the answer only (for example "Answer with only Yes or No."), because
SimSend's interviews are free text and the real survey had fixed options.

| Condition | Who answers |
|-----------|-------------|
| `crowd` | **SimSend's simulated customers** (primary). Personas made by SimSend's persona maker from a fixed benchmark brief (below), each asked in a fresh conversation exactly as SimSend's interview asks it. |
| `faceless` | The same number of answers from the same agent model, with a one-line system message ("You are an adult living in the United States.") and no persona. Shows whether the persona maker adds anything over a faceless crowd. |
| `direct` | One call per cell to the **Twitter agent model** (the one `crowd` mostly uses): "What percentage of US adults would buy <product> at $<price> (regular price $<regular>)? Answer with a number." Shows whether simulating a crowd beats just asking the same model. If the Reddit agent model differs, `direct` also runs on it as a side result. |

Reference points, computed from real data only:

- **Retest:** real shares in wave 3 against wave 4 for the same cells. Real people's own drift over two weeks. The
  paper says wave 4 repeated the pricing study; `prepare` confirms it. If prices were drawn again in wave 4, cell
  shares still compare. If wave 4 turns out not to have the pricing questions, there is no retest figure, and the
  note drops that sentence.
- **Sample floor:** the error you would expect between two independent real samples of the sizes used, worked out by
  bootstrap. No simulator can reliably beat it, because it is noise.

### The benchmark brief and the frozen crowd

- A fixed brief, committed as `backend/bench/twin2k/brief.md`, plays the role of a customer's upload. It describes a
  US online grocery and household goods shop whose audience is US adults of all ages, incomes and regions, with no
  product named (so personas aren't built around one item).
- The brief describes the shop's customer segments in a few sentences, as a real shop's brief would. That gives the
  ontology enough shopper types to work with, without being written to game the graph.
- `personas` runs SimSend's own steps on it once, through the services rather than HTTP: ontology, then the Zep graph
  (one-time Zep cost), then the entities. It keeps the entities that the product's own test
  (`OasisProfileGenerator._is_individual_entity`, given the ontology's kinds as preparation gives them) treats as
  individuals, the ones that get a consumer persona. Entities the product treats as organizations (brands, shops,
  media) are left out, because a purchase question doesn't fit a brand account. The report lists every entity kept or
  dropped, with its type and kind.
- This needs the persona-kind fix (branch `fix/persona-entity-kind`) merged first. Before it, any consumer type the
  ontology invented outside a fixed list got a brand-account persona.
- It needs **at least 5 distinct consumer entities** and stops otherwise. It runs the persona maker over them
  repeatedly until it has **N personas (default 300)**, spread equally over the entities, with the persona maker's own
  randomness (temperature 0.7) varying them. Personas from one entity are alike, so every interval resamples
  entities, not single personas (see "What the report says").
- The personas are **frozen** to `backend/bench/data/twin2k/personas-<hash>.jsonl`, named by a hash of the brief,
  the persona model and N. Runs reuse a frozen crowd, so Zep is only needed when the crowd is rebuilt. The report
  names the crowd file it used and lists the crowd's age, gender and country breakdown next to the real sample's.

### How an agent is asked

A `crowd` question is built exactly like the interviews that feed SimSend's reports (the `interview_agents` tool in
`backend/app/services/zep_tools.py`), for an agent with no simulation history. The score then describes the answers
reports actually quote.

- System message: OASIS's own `UserInfo` system message for that profile, cut at `# RESPONSE FORMAT`, as
  `oasis/social_agent/agent.py` does for interviews.
- User message: the report's interview prefix from `zep_tools.py`, used word for word, then the question as item
  `1.`, followed by "Start your answer with Yes or No." (or the catalogue's option labels). The prefix asks for 2–3
  sentences, so the answer word is read from the start of the reply, after an optional `Question 1:`.
- The prefix tells agents to say when they haven't experienced something. A reply that declines to answer counts as
  unreadable. The unreadable rate is reported per condition, because it is itself a finding about the product.
- The bench reads the prefix from the product code rather than copying it, so a product change shows up as a new
  prompt hash. That probably means moving the prefix to a module-level constant in `zep_tools.py`, a refactor that
  changes no behaviour.

SimSend interviews agents on both platforms (Twitter and Reddit), whose system messages differ (the Reddit one adds
age, gender, MBTI and country). Each call picks one platform by seeded coin flip, so the crowd reflects both without
doubling the cost.

**Models, as `backend/scripts/run_parallel_simulation.py` picks them:** Twitter agents use the swarm lane
(`SWARM_LLM_*`, falling back to `LLM_*`). Reddit agents use the boost lane (`LLM_BOOST_*`) when `LLM_BOOST_API_KEY` is
set, and the swarm lane otherwise. The persona model is `LLM_*`. So a setup names a persona model, a Twitter agent
model and a Reddit agent model (the last two may be the same), and each call uses the model for its platform.

### Sample sizes (defaults)

- Pricing: each persona answers every product at **3 price points** (seeded, spread evenly over the 11 points per
  product), each in a separate fresh call. Fresh calls carry no memory, so asking one persona several prices doesn't
  tilt the answers. With N = 300 that is 36,000 calls and about 82 answers per cell.
- `faceless` uses the same number of answers per cell. `direct` asks each cell once (440 calls).
- Experiments: each persona answers each experiment once, in one condition picked by seeded coin flip.

`run` prints the call count and the estimated cost before starting. On a Mistral small-class model this should come to
a few euros, and the cap stops anything bigger.

## The pipeline check (rounds or no rounds)

The crowd above has no social rounds. Real SimSend runs do: agents post, read and reply first. This check asks whether
the rounds move purchase answers, using **5 full runs on development products**.

- Each run gets a short committed brief (`backend/bench/twin2k/check/<product>.md`): a launch campaign for one
  development product at its regular price, aimed at US adults.
- The `check` command drives a **local** SimSend instance (Docker Compose on the owner's PC, `ADMIN_API_KEY` unset)
  through its API: graph, simulation create, prepare, start, then wait for completion. Runs use **10 rounds**, the
  free-tier cap and the length the December trial ran, with every other setting at its default. It never touches
  production.
- After the rounds, it asks every agent the product treats as an individual the purchase question for its run's
  product, at one seeded price, through SimSend's batch interview endpoint, using the same report prefix and question
  text as `crowd`. It then asks the same agents the same question with no history, the way `crowd` asks them.
- The report gives the paired difference in buy share (after rounds minus no rounds), with a 95% interval, over
  roughly 75 to 100 paired answers. With that few, the check finds only large shifts. It is a check, not a score.
- A shift **counts** when its 95% interval excludes zero and it is at least 5 points.
- Expected cost: about €0.60 of model calls and about 42 Zep credits per run (the December trial's numbers), so about
  €3 and 210 credits in all, at about 5 minutes per run.

If a shift counts, the report says so prominently: the main score was measured without the social discussion, and
real runs may differ by about that much.

## What the report says

Raw results go to `backend/bench/data/twin2k/runs/<run-id>.jsonl`: one line per call, with the condition, setup,
crowd file, question and cell, platform, the parsed answer, the raw reply, tokens if returned, and a hash of the
prompt. A Markdown report goes to `backend/bench/data/twin2k/reports/<date>-<HHMMSS>-<setup>.md` (git-ignored; never overwritten).

Pricing, per condition, development and sealed reported separately:

- **Mean absolute error** in percentage points between the simulated and real buy share, across cells. This is the
  headline number. Also shown: the same with the sample floor, and the retest error, as reference lines.
- **Level bias:** does the simulated crowd buy more or less than the real one, on average?
- **Price sensitivity:** per product, the slope of buy share against price, simulated against real, and the
  correlation of the two demand curves across price points.
- Share of unreadable answers (counted as missing, and their number shown).

Experiments: per experiment, the real and simulated effect, whether the direction matches, and the ratio of sizes.

Pipeline check: the paired shift and its interval.

A short "what this means" paragraph is written by the owner, not generated.

**Intervals.** Cells of one product move together, and personas of one entity are alike. So every interval is a
bootstrap that resamples **products** (all of a product's cells together), and for the simulated side also
**entities** (all of an entity's personas together). Resampling single cells or personas would make the intervals
look tighter than they are.

### Proposed reading (owner to confirm)

- The verdict is read on the **first sealed run** of the production setup, before any prompt change made with the
  development results in view. Later runs are for learning.
- `crowd` is the primary condition. SimSend's simulation is "adding value" if its sealed mean absolute error is
  lower than `direct`'s, with a 95% paired bootstrap interval of the difference (resampling products and entities)
  that excludes zero. With only 12 sealed products, only a clear difference will pass.
- `faceless`, the experiments and the pipeline check answer side questions and don't decide the verdict.
- Whatever the verdict, the owner reads the results before anything is shown in the product.

### When the product or the models change

- Every run records a **prompt hash**: a hash of the persona maker's system prompt, its individual persona prompt
  rendered with fixed dummy input, and the report's interview prefix.
- A sealed run is allowed once per (setup, prompt hash). After a model or prompt change, the new combination gets
  its own first sealed run, and the harness refuses a second.
- **Moving model names.** Production uses Mistral's `-latest` names, which Mistral can point at a newer model without
  notice. Every result line records the date and the model name the API returns, and the report flags runs whose
  returned names differ. A score is a measurement of the model as of its date.

## Later: the accuracy note (not built in this project)

Sketched here so the benchmark collects what the note would need. The owner decides after reading the results
whether to build it, and with what wording. Nothing below is built now.

- A `score` command would write `backend/app/data/benchmark_score.json` from one sealed run: the setup (persona and agent model
  names, base URL host), crowd file hash, date, the `crowd`, `direct` and floor errors, the retest error, the number
  of cells and answers, whether the pipeline check found a shift, and the attribution text. It is committed.
- When a report is generated, the note is filled from the score file and **stored on the report as a separate field**
  (for example `accuracy_note`), not inside `markdown_content`. Report chat feeds `markdown_content` to the LLM
  (`ReportAgent.chat`), so keeping the note apart keeps it away from every LLM call.
- The web report view (`frontend/src/components/Step4Report.vue`, which renders sections from the outline) shows the
  note below the last section. The Markdown download appends it at the end. So there is a small frontend change.
- English only for now, whatever the report's language. Translated templates can come later.
- Proposed wording, filled from the file:

  > **How accurate is this?** On a public benchmark of 2,058 real US adults (Twin-2K-500, Toubia et al. 2025, CC BY
  > 4.0), SimSend's simulated customers' purchase answers were on average X points from the real shares. Asking the
  > model directly was Y points off. The same people asked again two weeks later differed by Z points. The benchmark
  > covers US grocery and household purchases. It doesn't measure accuracy for your market.

- The note is shown only when all of these hold:
  - a setting `SIMSEND_ACCURACY_NOTE` is on (default off);
  - the score file exists;
  - the server's persona, Twitter agent and Reddit agent model names (resolved as `run_parallel_simulation.py`
    resolves them, `LLM_BOOST_*` included) equal the scored ones;
  - the runtime prompt hash equals the scored one.

  Otherwise the report is unchanged.
- Tests would pin: note absent by default, absent on a model or prompt mismatch, present and exact when everything
  matches, not in `markdown_content` and never sent to an LLM.

## Production setup

SimSend's settings on the server are in `/opt/SimSend/.env`, not in the platform's `/opt/simsend-platform/.env`
(that one holds the A/B tester's `OPENAI_MODEL=mistral-large-latest`). The deploy template
(`ab-test-advisor/deploy/simsend-pro/feedback.env.example`) sets:

| Role | Setting | Model |
|------|---------|-------|
| Persona maker (and ontology, report) | `LLM_MODEL_NAME` | `mistral-medium-latest` |
| Simulated customers, both platforms | `SWARM_LLM_MODEL_NAME` | `mistral-small-latest` |
| Reddit boost lane | `LLM_BOOST_*` | not set |

So the production setup is: persona model `mistral-medium-latest`, Twitter and Reddit agent model
`mistral-small-latest`, all on `https://api.mistral.ai/v1`. `direct` runs on `mistral-small-latest`. The owner
confirms the live file matches the template before the verdict run.

## Shape of the code

- `backend/bench/twin2k/` as a package, run from `backend/` as `uv run python -m bench.twin2k <command>`:
  - `prepare`: read the downloaded files, build real shares per cell and wave, the experiment conditions, the reference
    points and the split; write `backend/bench/data/twin2k/cells.json` and (once) `sealed.json`; print counts per
    step.
  - `personas --n 300 --setup NAME`: build or reuse the frozen crowd (needs Zep only when building).
  - `run --condition crowd|faceless|direct --setup NAME [--setup ...] [--sealed] [--max-cost EUR] [--yes]`
  - `check --base-url http://localhost:5001`: the pipeline check against a local instance.
  - `report [--run RUN_ID ...]`
- A **setup** names a persona model, a Twitter agent model and a Reddit agent model. Each is an OpenAI-compatible
  base URL, model name, sampling settings, prices per million input and output tokens, and the name of the
  environment variable holding its key.
  They live in `backend/bench/setups.json` (ignored by git), with a committed `setups.example.json`. A setup named
  `env` always exists and means "whatever `.env` configures", as the app reads it. Building and quick runs can use a
  local model (Ollama, LM Studio). The verdict uses the production setup (see "Production setup").
- A predictor interface: `async def answer(question, respondent) -> {"answer": ..., "raw": ...}`, with
  `respondent` being a frozen persona, a faceless stand-in or none (for `direct`). Option A's real-person twins will
  plug in here later.
- Resume: skip a call if the run file already has a result for (condition, setup, crowd hash, persona id, question,
  cell, platform, prompt hash).
- Concurrency per setup (default 8; a local setup will usually want 1), relying on the client's retries.
- Cost: estimate from prompt length (characters / 4) and 20 output tokens per answer (300 for `direct`), times the
  setup's prices; stop above `--max-cost` (default €10) unless `--yes`. A setup with no price needs `--yes`.
- Answer parsing: strict. "Yes" or "No" (or the catalogue's option labels) as the first word, and a number for
  `direct`. Anything else is unreadable.
- Standard library for the statistics (bootstrap, Wilson interval, slopes). No pandas or scipy.
- `.gitignore` gains `backend/bench/data/` and `backend/bench/setups.json`.
- Tests in `backend/tests/test_bench_twin2k.py`: a small hand-made catalogue and CSV covering cell building and the
  split staying stable, the sealed flag refusing, the interview prompt matching SimSend's (prefix plus OASIS system
  message, for both platforms), parsing, resume, the cost stop, and statistics against known values. They use a fake
  model, so no test calls a real model or Zep.

## Approaches considered

1. **Full pipeline for every score** (brief → graph → personas → rounds → interviews). Scores exactly what customers
   get, but each run costs about €0.60 plus Zep credits and 5 minutes, one at a time, so only a few dozen runs of
   about 20 agents each. The numbers would be too rough to quote. Used only for the pipeline check.
2. **SimSend's persona maker and interview, no rounds, on a frozen crowd** (chosen by the owner, with the small
   pipeline check). Cheap enough for hundreds of personas and tens of thousands of answers, so the score is firm, and
   it uses SimSend's own code for the parts that make the answers. It misses the effect of the rounds, which the
   check covers.
3. **Individual digital twins** (the paper's method: give the model a real person's answers and predict their
   held-out ones). Scores something SimSend doesn't do until option A. Deferred to that project.

## Decided by the owner

- Use the data for both an accuracy measure and grounding. Grounding means the report states its measured accuracy
  (option C). Real-person agents (option A) wait for non-US datasets. Option B was not chosen.
- Persona maker plus interview without rounds as the score, plus a small full-pipeline check.
- Fix the persona-kind bug (invented consumer types getting brand-account personas) before the benchmark scores the
  crowd. Done: SimSend#11, merged 2026-12-17.
- Run the benchmark and read the results before anything is shown in the product, whether or not the simulation
  beats asking the model directly. The accuracy note is decided after that.

## Calls made in this design (owner to check)

- Pricing study as the headline; consumer experiments as exploratory; personality and health scales unused.
- Crowd-level scoring (mean absolute error on buy share per cell), not individual matching.
- 12 of 40 products sealed, split by product; experiments development-only.
- Three conditions (`crowd`, `faceless`, `direct`) and two reference points (retest, sample floor).
- A fixed US grocery-shop brief that names customer segments, only the entities the product's own test treats as
  individuals, at least 5 of them, N = 300 personas frozen, 3 prices per product per persona, platform picked per
  call with that platform's model.
- Questions asked through the report's interview prefix (not the API endpoint's one-line prefix), with "Start your
  answer with Yes or No." added. Declined answers count as unreadable.
- `direct` on the Twitter agent model, so the verdict compares simulating with asking the same model.
- Intervals resample products and entities, not cells or personas.
- Pipeline check: 5 local runs of 10 rounds on development products, paired against the same agents without
  history. A shift counts at an interval excluding zero and at least 5 points.
- The verdict rule above, on the first sealed run of each (setup, prompt hash).
- The note sketch (for later): stored apart from the report text, shown in the web view and the download, English
  only, off by default, shown only when the models and the prompt hash match.
- `-latest` model names recorded with the date and the API's returned model name, rather than pinned.
- Code lives in this repo under `backend/bench/twin2k/`, written fresh.

## Open with the owner

- Confirm the live `/opt/SimSend/.env` matches the template's models (see "Production setup").
- After the results: whether to show accuracy in the product at all, and if so the note's wording.

## Left to the builder

- Module layout inside `backend/bench/twin2k/`, names, CLI details beyond the commands above.
- How to call the persona maker and graph services outside Flask (app context, config).
- How to read the experiments' conditions from the catalogue, and the exact effect measure per experiment.
- Matching OASIS's sampling settings for the agent model in `crowd` calls.
- Report formatting.

## Known limits

- **US only, 2025, groceries.** The score says how well SimSend's crowd matches US shoppers on everyday products. It
  says nothing about EU audiences, B2B buyers or new product categories.
- **Stated, not real, purchases.** The real answers are survey answers too, not sales.
- **Training-data overlap.** The dataset and paper have been public since May 2025, and the experiments are textbook
  problems the models know well. The pricing answers are less exposed, but a score far better than published results
  should be read with that in mind.
- **One brief.** A different brief would give a different crowd. The score describes the crowd made from this one.
