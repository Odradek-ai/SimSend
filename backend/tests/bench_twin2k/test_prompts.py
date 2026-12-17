import asyncio
import json

import pytest

from bench.twin2k import layout
from bench.twin2k.data import Arm, Product
from bench.twin2k.prompts import (
    answer_line,
    direct_messages,
    experiment_question,
    faceless_messages,
    interview_text,
    parse_choice,
    parse_number,
    parse_percent,
    persona_messages,
    pricing_question,
    prompt_hash,
)

WORDING = ("Please consider the following product category: {category}. Suppose you are in a grocery store, and you "
           "see the following product in that category: {product}. The product is priced at: {price}. Would you or "
           "would you not purchase this product?")
MILK = Product("loop01", "Test Milk, 1 gal", 4.0, "Dairy Products")
PRICING_OPTIONS = (layout.YES_LABEL, layout.NO_LABEL)
SHORT_OPTIONS = ("Yes", "No")


def _prefix():
    from app.services.zep_tools import REPORT_INTERVIEW_PROMPT_PREFIX
    return REPORT_INTERVIEW_PROMPT_PREFIX


# --- Questions ----------------------------------------------------------------------------------------------------


def test_pricing_question_fills_all_slots():
    assert pricing_question(WORDING, MILK, 4.8) == (
        "Please consider the following product category: Dairy Products. Suppose you are in a grocery store, and you "
        "see the following product in that category: Test Milk, 1 gal. The product is priced at: $4.80. Would you or "
        "would you not purchase this product?")


def test_pricing_question_at_zero_says_free_as_people_saw_it():
    text = pricing_question(WORDING, MILK, 0.0)
    assert "The product is priced at: $0 (product is free). Would you" in text
    assert layout.FREE_PRICE == "$0 (product is free)"


def test_pricing_question_keeps_braces_in_names():
    odd = Product("loop09", "Brand {X}", 2.0, "Odd {cat}")
    assert pricing_question("{category}|{product}|{price}", odd, 2.0) == "Odd {cat}|Brand {X}|$2.00"


def test_experiment_question_is_the_arm_text_on_one_line():
    arm = Arm("framing", "gain", "  Imagine that the U.S.\n is preparing   for an outbreak. ", ("A", "B"),
              {"A": 1, "B": 2}, None)
    assert experiment_question(arm) == "Imagine that the U.S. is preparing for an outbreak."


@pytest.mark.parametrize("options", [PRICING_OPTIONS, SHORT_OPTIONS, ("yes", "NO")])
def test_answer_line_yes_no(options):
    assert answer_line(options) == "Start your answer with Yes or No."


def test_answer_line_other_options():
    assert answer_line(("I strongly favor program A", "I favor program B")) == (
        "Start your answer with one of: I strongly favor program A / I favor program B.")
    assert answer_line(("No", "Yes")) == "Start your answer with one of: No / Yes."


def test_answer_line_without_options_asks_for_a_number():
    assert answer_line(()) == "Start your answer with a number."


def test_interview_text_is_report_prefix_plus_one_numbered_question():
    q = pricing_question(WORDING, MILK, 4.0)
    assert interview_text(q, PRICING_OPTIONS) == _prefix() + "1. " + q + "\nStart your answer with Yes or No."


# --- Messages -----------------------------------------------------------------------------------------------------


def test_faceless_messages():
    assert faceless_messages("Hello?") == [
        {"role": "system", "content": "You are an adult living in the United States."},
        {"role": "user", "content": "Hello?"},
    ]


def test_direct_messages():
    assert direct_messages(MILK, 4.8) == [{"role": "user", "content": (
        "What percentage of US adults would buy Test Milk, 1 gal at $4.80 (regular price $4.00)? "
        "Answer with a number.")}]


def test_direct_messages_at_zero_says_free():
    assert direct_messages(MILK, 0.0) == [{"role": "user", "content": (
        "What percentage of US adults would buy Test Milk, 1 gal at $0 (product is free) (regular price $4.00)? "
        "Answer with a number.")}]


def _profiles():
    from app.services.oasis_profile_generator import OasisAgentProfile
    return {
        "full": OasisAgentProfile(
            user_id=0, user_name="maria_lopez_42", name="Maria Lopez",
            bio="Mom of two, budget-minded, loves a good deal.",
            persona="Maria is 41 and works as a nurse.\nShe shops weekly at a discount grocer.\r\nShe reads labels.",
            age=41, gender="Female", mbti="ENFJ", country="Mexico", profession="Nurse",
            interested_topics=["groceries"]),
        "sparse": OasisAgentProfile(user_id=0, user_name="sam_k", name="Sam K", bio="Just a shopper.", persona=""),
        "persona_is_bio": OasisAgentProfile(user_id=0, user_name="lee", name="Lee", bio="Same text.",
                                            persona="Same text.", gender="男"),
    }


class _Captured(Exception):
    def __init__(self, messages):
        super().__init__("captured")
        self.messages = messages


def _oasis_interview_messages(tmp_path, monkeypatch, profile, platform, user_text):
    """Save the profile the way SimSend does, load it the way the simulation does, and capture what
    perform_interview would send to the model."""
    from app.services.oasis_profile_generator import OasisProfileGenerator
    from oasis import generate_reddit_agent_graph, generate_twitter_agent_graph

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    generator = OasisProfileGenerator(api_key="test-key")
    if platform == "twitter":
        path = tmp_path / "twitter_profiles.csv"
        generator.save_profiles([profile], str(path), platform="twitter")
        graph = asyncio.run(generate_twitter_agent_graph(profile_path=str(path)))
    else:
        path = tmp_path / "reddit_profiles.json"
        generator.save_profiles([profile], str(path), platform="reddit")
        graph = asyncio.run(generate_reddit_agent_graph(profile_path=str(path)))
    agent = graph.get_agent(0)

    async def capture(*args, openai_messages=None, **kwargs):
        raise _Captured(openai_messages)

    monkeypatch.setattr(agent, "_aget_model_response", capture)
    with pytest.raises(_Captured) as caught:
        asyncio.run(agent.perform_interview(user_text))
    return caught.value.messages, path


@pytest.mark.parametrize("kind", ["full", "sparse", "persona_is_bio"])
@pytest.mark.parametrize("platform", ["twitter", "reddit"])
def test_persona_messages_match_oasis_interview(tmp_path, monkeypatch, platform, kind):
    profile = _profiles()[kind]
    user_text = interview_text(pricing_question(WORDING, MILK, 4.0), PRICING_OPTIONS)
    sent, _ = _oasis_interview_messages(tmp_path, monkeypatch, profile, platform, user_text)
    assert persona_messages(profile.to_reddit_format(), platform, user_text) == sent


@pytest.mark.parametrize("kind", ["full", "sparse", "persona_is_bio"])
def test_reddit_persona_messages_same_from_saved_profile_file(tmp_path, monkeypatch, kind):
    """GET /api/simulation/<id>/profiles?platform=reddit returns the saved file, defaults filled in."""
    profile = _profiles()[kind]
    sent, path = _oasis_interview_messages(tmp_path, monkeypatch, profile, "reddit", "Q?")
    saved = json.loads(path.read_text(encoding="utf-8"))[0]
    assert persona_messages(saved, "reddit", "Q?") == sent


def test_persona_messages_print_nothing(capsys):
    profile = _profiles()["full"].to_reddit_format()
    persona_messages(profile, "reddit", "Q?")
    assert capsys.readouterr().out == ""


def test_persona_messages_refuse_unknown_platform():
    with pytest.raises(ValueError):
        persona_messages(_profiles()["full"].to_reddit_format(), "facebook", "Q?")


# --- Parsing ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("options", [PRICING_OPTIONS, SHORT_OPTIONS], ids=["pricing_labels", "short_labels"])
@pytest.mark.parametrize("reply, expected", [
    ("Yes.", "yes"),
    ("Question 1: **No**, I would rather keep my money.", "no"),
    ("yes, definitely", "yes"),
    ("I would buy it", "yes"),
    ("I would purchase it at that price.", "yes"),
    ("I would not buy it", "no"),
    ("I wouldn't purchase it.", "no"),
    ("**Question 1:** Yes, I would purchase the product.", "yes"),
    ("No, I would not purchase the product", "no"),
    ("NO", "no"),
    ("I haven't seen this product", None),
    ("Maybe", None),
    ("Not sure, it depends.", None),
    ("Nope", None),
    ("", None),
])
def test_parse_choice(options, reply, expected):
    want = {"yes": options[0], "no": options[1], None: None}[expected]
    assert parse_choice(reply, options) == want


def test_parse_choice_other_options_match_label_at_start():
    options = ("I strongly favor program A", "I favor program A", "I strongly favor program B")
    assert parse_choice("i strongly favor program b, because", options) == "I strongly favor program B"
    assert parse_choice("Question 1: I favor program A.", options) == "I favor program A"
    assert parse_choice("Program A, I think", options) is None


def test_parse_choice_prefers_the_longest_label_and_needs_a_boundary():
    options = ("$10", "$100", "$1,000")
    assert parse_choice("$100, since it is a lot of money", options) == "$100"
    assert parse_choice("$10.", options) == "$10"
    assert parse_choice("$1000", options) is None


@pytest.mark.parametrize("reply, expected", [
    ("About 35%", 35.0),
    ("35", 35.0),
    ("12.5% of adults", 12.5),
    ("Question 1: 40%", 40.0),
    ("0", 0.0),
    ("100%", 100.0),
    ("between 30 and 40", None),
    ("150%", None),
    ("-5%", None),
    ("I can't say", None),
])
def test_parse_percent(reply, expected):
    assert parse_percent(reply) == expected


@pytest.mark.parametrize("reply, expected", [
    ("About 1,000 feet.", 1000.0),
    ("1000", 1000.0),
    ("Question 1: I'd guess 350 feet tall. Redwoods can reach 380 feet.", 350.0),
    ("**Question 1:** 65 countries, I think.", 65.0),
    ("I think 12.5 percent", 12.5),
    ("1,250,000", 1250000.0),
    ("It is 300 feet, so 300 is my answer.", 300.0),
    ("Between 200 and 300 feet.", None),
    ("I have no idea.", None),
    ("I can't say. Maybe 40?", None),
    ("1. About 2,000 feet.", 2000.0),
])
def test_parse_number(reply, expected):
    assert parse_number(reply) == expected


# --- Hash ---------------------------------------------------------------------------------------------------------


def test_prompt_hash_is_stable_hex():
    h = prompt_hash()
    assert h == prompt_hash()
    assert len(h) == 64 and int(h, 16) >= 0


def test_prompt_hash_changes_with_prefix(monkeypatch):
    from app.services import zep_tools
    before = prompt_hash()
    monkeypatch.setattr(zep_tools, "REPORT_INTERVIEW_PROMPT_PREFIX", zep_tools.REPORT_INTERVIEW_PROMPT_PREFIX + "x")
    assert prompt_hash() != before


def test_interview_text_follows_the_prefix_constant(monkeypatch):
    from app.services import zep_tools
    monkeypatch.setattr(zep_tools, "REPORT_INTERVIEW_PROMPT_PREFIX", "P\n\n")
    assert interview_text("Q?", SHORT_OPTIONS) == "P\n\n1. Q?\nStart your answer with Yes or No."
