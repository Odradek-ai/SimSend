"""`check`: do SimSend's social rounds move purchase answers? Rounds versus no rounds, on the same agents.

For each of the first 5 development products (split-hash order) it drives a LOCAL SimSend through its API: a brief
rendered from check_brief.md, the graph, a simulation prepared and run for `rounds` rounds on both platforms. Then
every individual agent (gender male or female; organisations are "other") gets the product's purchase question at
one seeded price, on one seeded platform:

- check-after: through POST /api/simulation/interview/batch, after the rounds. The server adds
  optimize_interview_prompt's prefix.
- check-before: the same agent with no history, the way `crowd` asks: its system messages rebuilt from the profile
  file OASIS read, and the very text the server sent (prefix included), sent straight to that platform's model.

Platforms (controller ruling): an endpoint does return enough to rebuild a Twitter agent exactly, so both platforms
are used. GET /api/simulation/<id>/profiles/realtime?platform=twitter returns the rows of twitter_profiles.csv as
csv.DictReader reads them: username, description and the full user_char, the three fields OASIS's
generate_twitter_agent_graph puts in the agent's UserInfo. The endpoints that could not:
GET /profiles?platform=twitter reads twitter_profiles.json, which SimSend never writes, so it returns [];
GET /profiles?platform=reddit cuts the bio to 150 characters and has no user_char; GET /config holds agent activity
settings, not personas. Reddit agents are rebuilt from GET /profiles?platform=reddit, the saved reddit_profiles.json
OASIS reads. Both files are written from one profile list in one order, and OASIS numbers agents by position, so
agent_id is the index in either.

Lines go to run_dir/<run-id>.jsonl in the runner's format (RunFile), plus sim_id, agent_id, project_id, simsend_url
and rounds. The key is "<sim_id>:<agent_id>", the same on both sides, so shift() pairs them. The after side's
model fields name the setup's model for that platform: run the check with the setup the local SimSend runs (`env`).

Only localhost, 127.0.0.1 and ::1 are accepted, before any request; requests never go through a proxy and never
follow a redirect. Every request carries X-SimSend-Client: 1. Polls run every 5 s, at most 30 minutes per stage.
If the run stage fails, times out or is interrupted, POST /api/simulation/stop ends the rounds (they cost money)
before close-env. Before the batch interview, POST /api/simulation/env-status is polled until env_alive, so no
interview is sent to an environment that is not yet waiting for commands.
Resume: a product that already has answered lines on both sides (same setup fingerprint and prompt hash) is skipped.
"""

import asyncio
import csv
import hashlib
import io
import json
import random
import time
import urllib.error
import urllib.request
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean
from string import Template
from urllib.parse import urlparse

from . import layout, prompts, stats
from .data import Product
from .runner import (
    DONE,
    PREPARED_DIR,
    PRICE_WAVE,
    RUN_DIR,
    RunFile,
    _default_client,
    new_run_id,
    platform_for,
    price_indices,
    read_lines,
)
from .setups import Model, Setup, api_key, fingerprint
from .split import SALT, SEALED_PATH, load_prepared

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
CLIENT_HEADER = ("X-SimSend-Client", "1")
POLL_SECONDS = 5
STAGE_CAP_SECONDS = 30 * 60
REQUEST_TIMEOUT = 60
INTERVIEW_TIMEOUT = 600  # the server's cap on an interview timeout (MAX_INTERVIEW_TIMEOUT)
BATCH_SIZE = 200  # the server's cap on interviews per batch (MAX_BATCH_INTERVIEWS)
N_PRODUCTS = 5
INDIVIDUAL_GENDERS = ("male", "female")
AFTER, BEFORE = "check-after", "check-before"
CONDITIONS = (AFTER, BEFORE)
B = 2000
SEED = 20261217
MIN_SHIFT = 0.05
BRIEF_PATH = Path(__file__).with_name("check_brief.md")


class CheckRefused(Exception):
    """Stopped before any request (a non-local base URL, a missing API key)."""


class CheckFailed(Exception):
    """A request or a SimSend stage failed, or a stage took longer than the cap."""


# --- Products and brief -------------------------------------------------------------------------------------------


def check_base_url(base_url: str) -> str:
    """The base URL without a trailing slash; CheckRefused unless it is http(s) on a local host, with no path."""
    try:
        parsed = urlparse(base_url)
        parsed.port  # noqa: B018 -- raises ValueError on a bad port
    except ValueError as e:
        raise CheckRefused(f"not a usable base URL {base_url!r}: {e}") from e
    if (parsed.scheme not in ("http", "https") or parsed.hostname not in LOCAL_HOSTS or parsed.username
            or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise CheckRefused(f"the check only drives a local SimSend (http://localhost, 127.0.0.1 or [::1], no path); "
                           f"refusing {base_url!r}")
    return base_url.rstrip("/")


def check_products(dev_ids: list[str], n: int = N_PRODUCTS) -> list[str]:
    """The first n development IDs in split-hash order (sha256 of the split salt and the ID)."""
    return sorted(dev_ids, key=lambda i: hashlib.sha256((SALT + i).encode()).hexdigest())[:n]


def render_brief(product: Product) -> str:
    return Template(BRIEF_PATH.read_text(encoding="utf-8")).substitute(
        name=product.name, category=product.category, price=f"${product.regular_price:.2f}")


def _requirement(product: Product) -> str:
    return (f"Simulate how US adults react to the launch of {product.name} ({product.category}) at its regular "
            f"price of ${product.regular_price:.2f}, and whether they would buy it.")


# --- Twitter personas from the CSV --------------------------------------------------------------------------------


def twitter_user_infos(rows: list[dict]) -> list:
    """The UserInfo OASIS's generate_twitter_agent_graph builds for each row of twitter_profiles.csv.

    rows are the CSV's rows as csv.DictReader reads them (GET /profiles/realtime?platform=twitter). They are written
    back to CSV and read with pandas, as OASIS reads the file, so pandas' typing (a numeric username, an empty cell
    as NaN) is the same as in the simulation.
    """
    import pandas as pd
    from oasis.social_platform.config import UserInfo

    if not rows:
        return []
    buf = io.StringIO()
    writer = csv.writer(buf)
    columns = list(rows[0])
    writer.writerow(columns)
    for row in rows:
        writer.writerow([row.get(c, "") for c in columns])
    frame = pd.read_csv(io.StringIO(buf.getvalue()))
    return [UserInfo(name=frame["username"][i], description=frame["description"][i],
                     profile={"nodes": [], "edges": [], "other_info": {"user_profile": frame["user_char"][i]}},
                     recsys_type="twitter")
            for i in range(len(frame))]


def twitter_messages(rows: list[dict], agent_id: int, user_text: str) -> list[dict]:
    """What a Twitter agent with no history is sent when interviewed with user_text."""
    return prompts.info_messages(twitter_user_infos(rows)[agent_id], user_text)


# --- HTTP ---------------------------------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect becomes an HTTPError: never follow one off the local host


def urllib_send(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, bytes]:
    """One request with urllib, without proxies or redirects. Returns (status, body) for any HTTP status."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
                     + value.encode("utf-8") + b"\r\n")
    for name, (filename, content, ctype) in files.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                     f"Content-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class _Api:
    def __init__(self, base_url: str, send):
        self.base_url = base_url
        self.send = send

    def call(self, method: str, path: str, body: bytes | None = None, content_type: str | None = None,
             timeout: float = REQUEST_TIMEOUT) -> dict:
        """The response's `data`; CheckFailed on a transport error, a non-2xx status or success false."""
        headers = {CLIENT_HEADER[0]: CLIENT_HEADER[1]}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            status, raw = self.send(method, self.base_url + path, headers, body, timeout)
        except OSError as e:  # URLError, timeouts and refused connections are all OSErrors
            raise CheckFailed(f"{method} {path}: {e}") from e
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if not 200 <= status < 300 or not isinstance(payload, dict) or payload.get("success") is False:
            error = payload.get("error") if isinstance(payload, dict) else raw[:200]
            if isinstance(payload, dict) and error is None:
                error = (payload.get("data") or {}).get("error")
            raise CheckFailed(f"{method} {path}: HTTP {status}: {error}")
        return payload.get("data") or {}

    def get(self, path: str) -> dict:
        return self.call("GET", path)

    def post(self, path: str, data: dict, timeout: float = REQUEST_TIMEOUT) -> dict:
        return self.call("POST", path, json.dumps(data).encode("utf-8"), "application/json", timeout)

    def post_multipart(self, path: str, fields: dict, files: dict) -> dict:
        body, ctype = _multipart(fields, files)
        return self.call("POST", path, body, ctype)


async def _poll(what: str, fetch, status_of, done: tuple, failed: tuple, sleep, clock) -> dict:
    start = clock()
    while True:
        data = fetch()
        status = status_of(data)
        if status in done:
            return data
        if status in failed:
            raise CheckFailed(f"{what} {status}: {data.get('error') or data.get('message') or ''}".rstrip(": "))
        if clock() - start >= STAGE_CAP_SECONDS:
            raise CheckFailed(f"{what} not finished after {STAGE_CAP_SECONDS // 60} minutes (last status "
                              f"{status!r})")
        await sleep(POLL_SECONDS)


# --- Running ------------------------------------------------------------------------------------------------------


def _finished_products(run_dir: Path, fp: str, p_hash: str) -> set[str]:
    """Products with an answered line on both sides for this fingerprint and prompt hash."""
    if not Path(run_dir).exists():
        return set()
    sides: dict[str, set[str]] = defaultdict(set)
    for x in read_lines(run_dir):
        if (x.get("condition") in CONDITIONS and x.get("fingerprint") == fp and x.get("prompt_hash") == p_hash
                and x.get("status") in DONE):
            sides[x["condition"]].add(x.get("product_id"))
    return sides[AFTER] & sides[BEFORE]


def _model(setup: Setup, platform: str) -> Model:
    return setup.twitter if platform == "twitter" else setup.reddit


async def run_check(base_url: str, setup: Setup, run_dir: Path = RUN_DIR, rounds: int = 10, http=None,
                    client_factory=None, *, prepared_dir: Path = PREPARED_DIR, sealed_path: Path = SEALED_PATH,
                    n_products: int = N_PRODUCTS, sleep=None, clock=None) -> str:
    """Run the check on each unfinished check product; returns the run ID (lines in run_dir/<run-id>.jsonl).

    http(method, url, headers, body, timeout) -> (status, body) defaults to urllib_send; client_factory(Model)
    makes the before side's model clients, as in runner.run. Raises CheckRefused before any request, CheckFailed
    when a request or a stage fails (the lines written so far stay, and a rerun resumes).
    """
    base_url = check_base_url(base_url)
    from app.api.simulation import optimize_interview_prompt

    if client_factory is None:
        for model in (setup.twitter, setup.reddit):
            try:
                api_key(model)
            except RuntimeError as e:
                raise CheckRefused(str(e)) from e
    api = _Api(base_url, http or urllib_send)
    sleep = sleep or asyncio.sleep
    clock = clock or time.monotonic
    run_dir = Path(run_dir)

    dataset = load_prepared(Path(prepared_dir))
    sealed_ids = set(json.loads(Path(sealed_path).read_text(encoding="utf-8")))
    by_id = {p.id: p for p in dataset.products}
    positions = {pid: pos for pos, pid in enumerate(sorted(by_id))}
    prices = {(c.product_id, c.price_index): c.price for c in dataset.cells if c.wave == PRICE_WAVE}
    products = check_products(sorted(set(by_id) - sealed_ids), n_products)
    fp, p_hash = fingerprint(setup), prompts.prompt_hash()
    finished = _finished_products(run_dir, fp, p_hash)
    todo = [p for p in products if p not in finished]
    run_id = new_run_id(run_dir, "check")
    print(f"check: {len(products)} products, {len(products) - len(todo)} already done, {len(todo)} to run "
          f"against {base_url}, {rounds} rounds each")
    if not todo:
        return run_id

    factory = client_factory or _default_client
    clients: dict[tuple[str, str, str], object] = {}
    for platform in ("twitter", "reddit"):
        m = _model(setup, platform)
        if (m.base_url, m.model, m.key_env) not in clients:
            clients[(m.base_url, m.model, m.key_env)] = factory(m)
    out = RunFile(run_dir, run_id)
    sem = asyncio.Semaphore(max(1, setup.concurrency))

    def line(condition: str, product: Product, sim_id: str, project_id: str, q: dict) -> dict:
        m = _model(setup, q["platform"])
        return {
            "run_id": run_id, "condition": condition, "setup": setup.name, "fingerprint": fp, "crowd_hash": None,
            "prompt_hash": p_hash, "sealed": False, "key": f"{sim_id}:{q['agent_id']}", "persona_id": None,
            "product_id": product.id, "price_index": q["price_index"], "price": q["price"], "experiment": None,
            "arm": None, "platform": q["platform"], "model_role": q["platform"], "requested_model": m.model,
            "base_url": m.base_url, "returned_model": None, "answer": None, "raw": None, "prompt_tokens": None,
            "completion_tokens": None, "sim_id": sim_id, "agent_id": q["agent_id"], "project_id": project_id,
            "simsend_url": base_url, "rounds": rounds,
            "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    async def ask_before(product: Product, sim_id: str, project_id: str, q: dict) -> None:
        m = _model(setup, q["platform"])
        x = line(BEFORE, product, sim_id, project_id, q)
        async with sem:
            x["date"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            try:
                response = await clients[(m.base_url, m.model, m.key_env)].chat.completions.create(
                    model=m.model, messages=q["messages"])
                raw = response.choices[0].message.content or ""
                usage = getattr(response, "usage", None)
                answer = prompts.parse_choice(raw, dataset.pricing_options)
                x.update(returned_model=getattr(response, "model", None), raw=raw, answer=answer,
                         prompt_tokens=getattr(usage, "prompt_tokens", None),
                         completion_tokens=getattr(usage, "completion_tokens", None),
                         status="unreadable" if answer is None else "ok")
            except Exception as e:  # the SDK has retried already; record and carry on
                x.update(status="error", error=f"{type(e).__name__}: {e}")
        out.write(x)

    async def one_product(product: Product) -> None:
        brief = render_brief(product).encode("utf-8")
        onto = api.post_multipart("/api/graph/ontology/generate",
                                  {"simulation_requirement": _requirement(product),
                                   "project_name": f"twin2k check {product.id}"},
                                  {"files": ("brief.md", brief, "text/markdown")})
        project_id = onto["project_id"]
        print(f"{product.id}: project {project_id}")
        task_status = lambda d: d.get("status")  # noqa: E731 -- a one-line status reader
        if onto.get("task_id"):
            await _poll("ontology", lambda: api.get(f"/api/graph/task/{onto['task_id']}"), task_status,
                        ("completed",), ("failed",), sleep, clock)
        build = api.post("/api/graph/build", {"project_id": project_id})
        await _poll("graph build", lambda: api.get(f"/api/graph/task/{build['task_id']}"), task_status,
                    ("completed",), ("failed",), sleep, clock)
        sim_id = api.post("/api/simulation/create", {"project_id": project_id})["simulation_id"]
        prep = api.post("/api/simulation/prepare", {"simulation_id": sim_id})
        if prep.get("status") != "ready":
            status_body = {"simulation_id": sim_id, **({"task_id": prep["task_id"]} if prep.get("task_id") else {})}
            await _poll("preparation", lambda: api.post("/api/simulation/prepare/status", status_body), task_status,
                        ("ready", "completed"), ("failed",), sleep, clock)
        print(f"{product.id}: simulation {sim_id} prepared, running {rounds} rounds")
        api.post("/api/simulation/start", {"simulation_id": sim_id, "platform": "parallel", "max_rounds": rounds})
        try:
            try:
                await _poll("simulation run", lambda: api.get(f"/api/simulation/{sim_id}/run-status"),
                            lambda d: d.get("runner_status"), ("completed",), ("failed", "stopped", "stopping"),
                            sleep, clock)
            except BaseException:  # failed, timed out, or interrupted (Ctrl-C): stop the paid rounds first
                try:
                    api.post("/api/simulation/stop", {"simulation_id": sim_id})
                except CheckFailed as e:
                    print(f"{product.id}: warning: stopping simulation {sim_id} failed: {e}")
                raise
            reddit = api.get(f"/api/simulation/{sim_id}/profiles?platform=reddit").get("profiles") or []
            rows = api.get(f"/api/simulation/{sim_id}/profiles/realtime?platform=twitter").get("profiles") or []
            if len(rows) != len(reddit) or any(str(r.get("username")) != str(p.get("username"))
                                               for r, p in zip(rows, reddit)):
                raise CheckFailed(f"{sim_id}: the Twitter and Reddit profile files do not list the same agents")
            infos = twitter_user_infos(rows)
            questions = []
            for agent_id, profile in enumerate(reddit):
                if profile.get("gender") not in INDIVIDUAL_GENDERS:
                    continue
                # The agent ID is the slot: consecutive agents walk through the 11 prices.
                index = price_indices(agent_id, positions[product.id], 1)[0]
                price = prices[(product.id, index)]
                platform = platform_for(agent_id, f"{product.id}:{index}")
                text = prompts.interview_text(prompts.pricing_question(dataset.pricing_question, product, price),
                                              dataset.pricing_options)
                sent = optimize_interview_prompt(text)
                messages = (prompts.info_messages(infos[agent_id], sent) if platform == "twitter"
                            else prompts.persona_messages(profile, "reddit", sent))
                questions.append({"agent_id": agent_id, "platform": platform, "price_index": index,
                                  "price": price, "text": text, "messages": messages})
            if not questions:
                raise CheckFailed(f"{sim_id}: no individual agents to interview")
            await _poll("interview environment (env-status)",
                        lambda: api.post("/api/simulation/env-status", {"simulation_id": sim_id}),
                        lambda d: bool(d.get("env_alive")), (True,), (), sleep, clock)
            print(f"{product.id}: interviewing {len(questions)} individuals after the rounds")
            results: dict = {}
            for start in range(0, len(questions), BATCH_SIZE):
                chunk = questions[start:start + BATCH_SIZE]
                data = api.post("/api/simulation/interview/batch", {
                    "simulation_id": sim_id, "timeout": INTERVIEW_TIMEOUT,
                    "interviews": [{"agent_id": q["agent_id"], "prompt": q["text"], "platform": q["platform"]}
                                   for q in chunk]}, timeout=INTERVIEW_TIMEOUT + 60)
                results.update((data.get("result") or {}).get("results") or {})
            for q in questions:
                x = line(AFTER, product, sim_id, project_id, q)
                r = results.get(f"{q['platform']}_{q['agent_id']}") or {}
                raw = r.get("response")
                if raw is None:
                    x.update(status="error", error=r.get("error") or "no interview response")
                else:
                    answer = prompts.parse_choice(raw, dataset.pricing_options)
                    x.update(raw=raw, answer=answer, status="unreadable" if answer is None else "ok")
                out.write(x)
        finally:
            try:
                api.post("/api/simulation/close-env", {"simulation_id": sim_id})
            except CheckFailed as e:
                print(f"{product.id}: warning: closing the environment of {sim_id} failed: {e}")
        print(f"{product.id}: asking the same {len(questions)} agents with no history")
        results_before = await asyncio.gather(*(ask_before(product, sim_id, project_id, q) for q in questions),
                                              return_exceptions=True)
        failures = [r for r in results_before if isinstance(r, BaseException)]
        if failures:
            raise failures[0]

    try:
        for product_id in todo:
            await one_product(by_id[product_id])
    finally:
        out.close()
        for client in clients.values():
            close = getattr(client, "close", None)
            if close is not None:
                await close()
    lines = [x for x in read_lines(run_dir) if x.get("fingerprint") == fp and x.get("prompt_hash") == p_hash]
    s = shift(lines)
    print(f"Run file: {out.path}")
    print(f"Shift (after rounds - no rounds): {_fmt(s)}")
    return run_id


# --- Scoring ------------------------------------------------------------------------------------------------------


def shift(lines: list[dict], b: int = B, seed: int = SEED) -> dict:
    """After-rounds minus no-rounds buy share over paired answers, with a 95% percentile bootstrap interval.

    Pairs are (sim_id, agent_id) with an `ok` final line on both sides (the last line per key counts). `counts` is
    true when the interval excludes 0 and the shift is at least 5 points.
    """
    final = stats.final_lines([x for x in lines if x.get("condition") in CONDITIONS])
    sides: dict[str, dict[tuple, bool]] = {c: {} for c in CONDITIONS}
    for x in final:
        if x.get("status") == "ok" and x.get("answer") in (layout.YES_LABEL, layout.NO_LABEL):
            sides[x["condition"]][(x.get("sim_id"), x.get("agent_id"))] = x["answer"] == layout.YES_LABEL
    keys = sorted(set(sides[AFTER]) & set(sides[BEFORE]), key=str)
    d = [int(sides[AFTER][k]) - int(sides[BEFORE][k]) for k in keys]
    if not d:
        return {"diff": None, "low": None, "high": None, "n_pairs": 0, "counts": False}
    diff = fmean(d)
    rng = random.Random(seed)
    n = len(d)
    draws = sorted(fmean(d[rng.randrange(n)] for _ in range(n)) for _ in range(b))
    low, high = stats._percentile(draws, 0.025), stats._percentile(draws, 0.975)
    counts = (low > 0 or high < 0) and abs(diff) >= MIN_SHIFT
    return {"diff": diff, "low": low, "high": high, "n_pairs": n, "counts": counts}


def _fmt(s: dict) -> str:
    if not s["n_pairs"]:
        return "no paired answers"
    return (f"{s['diff'] * 100:+.1f} pts over {s['n_pairs']} paired answers, 95% interval {s['low'] * 100:+.1f} to "
            f"{s['high'] * 100:+.1f}; {'counts' if s['counts'] else 'does not count'}")
