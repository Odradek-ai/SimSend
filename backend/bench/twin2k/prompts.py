"""The prompts the benchmark sends, built to match what SimSend's own report interviews send.

A report interview (ZepToolsService.interview_agents) sends REPORT_INTERVIEW_PROMPT_PREFIX plus numbered questions
to a simulated agent; OASIS's SocialAgent.perform_interview then wraps that text with the agent's system message.
persona_messages rebuilds that message list for an agent with no history, so the benchmark can ask the same
question without running a simulation. Tests check it against a real SocialAgent.

Standard library only; the app modules (and OASIS, which is slow to import and opens a log file under ./log) are
imported when first needed.
"""

import contextlib
import functools
import hashlib
import io
import re

from . import layout
from .data import Arm, Product

FACELESS_SYSTEM = "You are an adult living in the United States."
PLATFORMS = ("twitter", "reddit")

# What SimSend's _save_reddit_json writes when a profile field is empty; OASIS reads the saved file.
_REDDIT_DEFAULT_AGE = 30
_REDDIT_DEFAULT_MBTI = "ISTJ"
_REDDIT_DEFAULT_COUNTRY = "United States"


def _report_prefix() -> str:
    from app.services import zep_tools  # read at call time, so the constant is the one in use
    return zep_tools.REPORT_INTERVIEW_PROMPT_PREFIX


@functools.lru_cache(maxsize=1)
def _generator():
    from app.services.oasis_profile_generator import OasisProfileGenerator
    return OasisProfileGenerator(api_key="dummy-key-never-used")  # only its prompt builders are called


def _price_text(price: float) -> str:
    return layout.FREE_PRICE if price == 0 else f"${price:.2f}"


# --- Questions ----------------------------------------------------------------------------------------------------


def pricing_question(wording: str, product: Product, price: float) -> str:
    """The survey's pricing question for one product at one price (0 written as people saw it)."""
    return wording.format(category=product.category, product=product.name, price=_price_text(price))


def experiment_question(arm: Arm) -> str:
    """The arm's question text on one line, as one numbered report-interview question."""
    return " ".join(arm.question_text.split())


def _is_yes_no(options: tuple[str, ...]) -> bool:
    return (len(options) == 2 and options[0].strip().lower().startswith("yes")
            and options[1].strip().lower().startswith("no"))


def answer_line(options: tuple[str, ...]) -> str:
    if _is_yes_no(options):
        return "Start your answer with Yes or No."
    if not options:
        return "Start your answer with a number."  # free-number questions (anchoring estimates)
    return f"Start your answer with one of: {' / '.join(options)}."


def interview_text(question: str, options: tuple[str, ...]) -> str:
    """What a report interview with this one question sends, plus a line saying how to start the answer."""
    return _report_prefix() + "1. " + question + "\n" + answer_line(options)


# --- Messages -----------------------------------------------------------------------------------------------------


def _one_line(text: str) -> str:
    return text.replace("\n", " ").replace("\r", " ")


def _user_info(profile: dict, platform: str):
    """The UserInfo OASIS builds for this agent, from the profile file SimSend saves for the platform."""
    from oasis.social_platform.config import UserInfo

    other: dict
    if platform == "twitter":
        # _save_twitter_csv: user_char is bio, plus " " + persona when that differs; newlines become spaces.
        # generate_twitter_agent_graph: name <- username, description <- description, user_profile <- user_char.
        bio = profile.get("bio") or ""
        persona = profile.get("persona")
        user_char = f"{bio} {persona}" if persona and persona != bio else bio
        other = {"user_profile": _one_line(user_char)}
        description = _one_line(bio)
    elif platform == "reddit":
        # _save_reddit_json fills empty fields; generate_reddit_agent_graph copies them into other_info.
        name = profile.get("name")
        other = {
            "user_profile": profile.get("persona") or f"{name} is a participant in social discussions.",
            "mbti": profile.get("mbti") or _REDDIT_DEFAULT_MBTI,
            "gender": _generator()._normalize_gender(profile.get("gender")),
            "age": profile.get("age") or _REDDIT_DEFAULT_AGE,
            "country": profile.get("country") or _REDDIT_DEFAULT_COUNTRY,
        }
        bio = profile.get("bio")
        description = bio[:150] if bio else f"{name}"
    else:
        raise ValueError(f"unknown platform {platform!r} (expected one of {PLATFORMS})")
    return UserInfo(
        name=profile.get("username"),
        description=description,
        profile={"nodes": [], "edges": [], "other_info": other},
        recsys_type=platform,
    )


def persona_messages(profile: dict, platform: str, user_text: str) -> list[dict]:
    """The messages SocialAgent.perform_interview sends for this agent when it has no history.

    profile is the Reddit-format dict (OasisAgentProfile.to_reddit_format(), or the saved reddit_profiles.json
    entry). perform_interview sends the system message (cut at "# RESPONSE FORMAT"), then the agent's memory, then
    the question. A fresh agent's memory already holds the system message, so it appears twice.
    """
    return info_messages(_user_info(profile, platform), user_text)


def info_messages(info, user_text: str) -> list[dict]:
    """The messages perform_interview sends for an agent with this OASIS UserInfo and no history."""
    with contextlib.redirect_stdout(io.StringIO()):  # UserInfo's Reddit message prints the profile
        system = info.to_system_message()
    return [
        {"role": "system", "content": system.split("# RESPONSE FORMAT")[0]},
        {"role": "system", "content": system},
        {"role": "user", "content": user_text},
    ]


def faceless_messages(user_text: str) -> list[dict]:
    return [{"role": "system", "content": FACELESS_SYSTEM}, {"role": "user", "content": user_text}]


def direct_messages(product: Product, price: float) -> list[dict]:
    return [{"role": "user", "content": (
        f"What percentage of US adults would buy {product.name} at {_price_text(price)} "
        f"(regular price ${product.regular_price:.2f})? Answer with a number.")}]


# --- Parsing ------------------------------------------------------------------------------------------------------

# Markup and the "Question 1:" / "Answer:" lead-in the report prefix asks for, before the answer itself.
_LEAD = re.compile(r"^(?:[\s*_#>\"'`]*(?:question\s*\d+\s*[:.)-]|answer\s*:))*[\s*_#>\"'`]*", re.IGNORECASE)
_YES = re.compile(r"^(?:yes\b|i would (?:buy|purchase)\b)", re.IGNORECASE)
_NO = re.compile(r"^(?:no\b|i (?:would not|wouldn't|wouldn’t) (?:buy|purchase)\b)", re.IGNORECASE)
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _answer(reply: str) -> str:
    return _LEAD.sub("", reply.strip(), count=1)


def parse_choice(reply: str, options: tuple[str, ...]) -> str | None:
    """The option the reply starts with, or None.

    Yes/no questions also take "yes ..." / "no ..." and "I would (not) buy/purchase ...". Other options match by
    label, case-insensitively, at the start of the answer and followed by a non-word character; the longest wins.
    """
    text = _answer(reply)
    if _is_yes_no(options):
        if _YES.match(text):
            return options[0]
        if _NO.match(text):
            return options[1]
        return None
    lowered = text.lower()
    for option in sorted(options, key=len, reverse=True):
        label = option.strip().lower()
        if label and lowered.startswith(label):
            rest = lowered[len(label):]
            if not rest or not (rest[0].isalnum() or rest[0] == "_"):
                return option
    return None


def parse_percent(reply: str) -> float | None:
    """The one number in the reply, if it is between 0 and 100; None for none, several, or out of range."""
    numbers = {float(n) for n in _NUMBER.findall(_answer(reply))}
    if len(numbers) != 1:
        return None
    value = numbers.pop()
    return value if 0 <= value <= 100 else None


# A number with thousands commas ("1,000") or without; a decimal part is allowed.
_GROUPED_NUMBER = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n")
_LIST_MARKER = re.compile(r"1[.)]\s+")


def parse_number(reply: str) -> float | None:
    """The number in the reply's first sentence, for free-number questions (the anchoring estimates).

    Commas group thousands. None when the first sentence has no number, or two different ones ("200 or 300").
    A leading "1." list marker (the question's number) is skipped when more digits follow it.
    """
    text = _answer(reply)
    marker = _LIST_MARKER.match(text)
    if marker and re.search(r"\d", text[marker.end():]):
        text = text[marker.end():]
    first = _SENTENCE_END.split(text, maxsplit=1)[0]
    numbers = {float(n.replace(",", "")) for n in _GROUPED_NUMBER.findall(first)}
    return numbers.pop() if len(numbers) == 1 else None


# --- Hash ---------------------------------------------------------------------------------------------------------


def prompt_hash() -> str:
    """Changes whenever SimSend's persona-generation prompts or the report interview prefix change."""
    generator = _generator()
    parts = (
        generator._get_system_prompt(True),
        generator._build_individual_persona_prompt("Name", "Type", "Summary", {}, "Context"),
        _report_prefix(),
    )
    digest = hashlib.sha256()
    for part in parts:
        data = part.encode("utf-8")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()
