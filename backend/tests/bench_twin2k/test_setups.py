import json

import pytest

from bench.twin2k.setups import MissingKey, Model, Setup, api_key, fingerprint, load_setup

BASE = {
    "LLM_API_KEY": "k-main",
    "LLM_BASE_URL": "https://main.example/v1",
    "LLM_MODEL_NAME": "main-model",
}


def _env(**extra):
    return {**BASE, **extra}


def test_env_setup_without_boost_uses_swarm_for_reddit(tmp_path):
    env = _env(SWARM_LLM_API_KEY="k-swarm", SWARM_LLM_BASE_URL="https://swarm.example/v1",
               SWARM_LLM_MODEL_NAME="swarm-model")
    s = load_setup("env", tmp_path / "none.json", env=env)
    assert s.persona == Model("https://main.example/v1", "main-model", "LLM_API_KEY", None, None)
    assert s.twitter == Model("https://swarm.example/v1", "swarm-model", "SWARM_LLM_API_KEY", None, None)
    assert s.reddit == s.twitter


def test_env_setup_with_boost_uses_boost_for_reddit(tmp_path):
    env = _env(LLM_BOOST_API_KEY="k-boost", LLM_BOOST_BASE_URL="https://boost.example/v1",
               LLM_BOOST_MODEL_NAME="boost-model")
    s = load_setup("env", tmp_path / "none.json", env=env)
    assert s.reddit == Model("https://boost.example/v1", "boost-model", "LLM_BOOST_API_KEY", None, None)
    assert s.twitter.model == "main-model"


def test_env_setup_falls_back_to_llm_without_swarm(tmp_path):
    s = load_setup("env", tmp_path / "none.json", env=_env())
    assert s.twitter == Model("https://main.example/v1", "main-model", "LLM_API_KEY", None, None)
    assert s.reddit == s.twitter


def _setup(name="a", model="m", price=1.0):
    m = Model("http://x/v1", model, "K", price, price)
    return Setup(name, m, m, m)


def test_fingerprint_ignores_name_and_prices():
    assert fingerprint(_setup("a", price=1.0)) == fingerprint(_setup("b", price=None))
    assert fingerprint(_setup(model="m1")) != fingerprint(_setup(model="m2"))


def test_missing_key_names_env_var(monkeypatch):
    monkeypatch.delenv("BENCH_TEST_KEY", raising=False)
    with pytest.raises(RuntimeError, match="BENCH_TEST_KEY"):
        api_key(Model("u", "m", "BENCH_TEST_KEY", None, None))
    monkeypatch.setenv("BENCH_TEST_KEY", "secret")
    assert api_key(Model("u", "m", "BENCH_TEST_KEY", None, None)) == "secret"


def test_unknown_setup_lists_known_names(tmp_path):
    p = tmp_path / "setups.json"
    p.write_text(json.dumps({"_note": "x", "alpha": {}, "beta": {}}))
    with pytest.raises(ValueError) as e:
        load_setup("nope", p)
    assert "alpha" in str(e.value) and "beta" in str(e.value) and "env" in str(e.value)


def test_example_file_loads(tmp_path):
    from pathlib import Path
    ex = Path(__file__).resolve().parents[2] / "bench" / "setups.example.json"
    s = load_setup("mistral-prod", ex)
    assert (s.persona.model, s.twitter.model) == ("mistral-medium-latest", "mistral-small-latest")
    assert s.persona.price_in is None
    assert load_setup("local", ex).concurrency == 1


def test_env_setup_boost_without_base_url_uses_openai_default(tmp_path):
    env = _env(LLM_BOOST_API_KEY="k-boost", LLM_BOOST_MODEL_NAME="boost-model")
    s = load_setup("env", tmp_path / "none.json", env=env)
    assert s.reddit.base_url == "https://api.openai.com/v1"


def test_missing_key_is_a_runtime_error_naming_the_variable(monkeypatch):
    monkeypatch.delenv("BENCH_TEST_KEY_NOT_SET", raising=False)
    with pytest.raises(MissingKey, match="export BENCH_TEST_KEY_NOT_SET"):
        api_key(Model("http://x/v1", "m", "BENCH_TEST_KEY_NOT_SET", None, None))
    assert issubclass(MissingKey, RuntimeError)
