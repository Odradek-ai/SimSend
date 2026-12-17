"""Named model setups for the Twin-2K benchmark.

A setup says which model plays each role (persona generation, Twitter agents,
Reddit agents). The special setup "env" mirrors how the app resolves its own
models, so the benchmark can score exactly what production would run.
"""

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional


class MissingKey(RuntimeError):
    """An API key the setup names is not in the environment."""


@dataclass(frozen=True)
class Model:
    base_url: str
    model: str
    key_env: str
    price_in: Optional[float]  # EUR per million tokens
    price_out: Optional[float]


@dataclass(frozen=True)
class Setup:
    name: str
    persona: Model
    twitter: Model
    reddit: Model
    concurrency: int = 8


def _env_setup(env: Mapping[str, str]) -> Setup:
    """Build a setup the way app/config.py and run_parallel_simulation.py do."""
    base = env.get("LLM_BASE_URL") or "https://api.openai.com/v1"
    model = env.get("LLM_MODEL_NAME") or "gpt-4o-mini"
    persona = Model(base, model, "LLM_API_KEY", None, None)

    # Twitter uses the swarm lane: each field falls back to LLM_* on its own.
    swarm_key_env = "SWARM_LLM_API_KEY" if env.get("SWARM_LLM_API_KEY") else "LLM_API_KEY"
    twitter = Model(
        env.get("SWARM_LLM_BASE_URL") or base,
        env.get("SWARM_LLM_MODEL_NAME") or model,
        swarm_key_env,
        None,
        None,
    )

    if env.get("LLM_BOOST_API_KEY"):
        reddit = Model(
            # The script passes no url when this is empty, so the OpenAI SDK
            # default (api.openai.com/v1) applies, not LLM_BASE_URL.
            env.get("LLM_BOOST_BASE_URL") or "https://api.openai.com/v1",
            env.get("LLM_BOOST_MODEL_NAME") or model,
            "LLM_BOOST_API_KEY",
            None,
            None,
        )
    else:
        reddit = twitter
    return Setup("env", persona, twitter, reddit)


def _load_dotenv_once() -> None:
    from dotenv import load_dotenv  # already a backend dependency

    root_env = Path(__file__).resolve().parents[3] / ".env"
    if root_env.exists():
        load_dotenv(root_env, override=False)
    else:
        load_dotenv(override=False)


def _model_from_dict(d: dict) -> Model:
    return Model(d["base_url"], d["model"], d["key_env"], d.get("price_in"), d.get("price_out"))


def load_setup(
    name: str,
    path: Path = Path("bench/setups.json"),
    env: Optional[Mapping[str, str]] = None,
) -> Setup:
    """Load a named setup. `env` (for tests) replaces the process environment
    and skips .env loading."""
    if name == "env":
        if env is None:
            _load_dotenv_once()
            env = os.environ
        return _env_setup(env)

    data = {}
    path = Path(path)
    if path.exists():
        data = {k: v for k, v in json.loads(path.read_text()).items() if not k.startswith("_")}
    if name not in data:
        known = ", ".join(sorted([*data, "env"]))
        raise ValueError(f"Unknown setup {name!r}. Known setups: {known}")
    d = data[name]
    return Setup(
        name,
        _model_from_dict(d["persona"]),
        _model_from_dict(d["twitter"]),
        _model_from_dict(d["reddit"]),
        int(d.get("concurrency", 8)),
    )


def fingerprint(setup: Setup) -> str:
    """Stable hash of which models run; names and prices are excluded."""
    pairs = [[m.base_url, m.model] for m in (setup.persona, setup.twitter, setup.reddit)]
    return hashlib.sha256(json.dumps(pairs).encode()).hexdigest()


def api_key(model: Model) -> str:
    key = os.environ.get(model.key_env)
    if not key:
        raise MissingKey(f"API key not set: export {model.key_env} (needed for model {model.model!r})")
    return key
