"""List prices per million tokens, and the model names they belong to.

The tables and the name rules are orca's (stablyai/orca @ 19f0a42, MIT; see
THIRD_PARTY_NOTICES.md):
- Claude: tmp/orca/src/main/claude-usage/claude-model-pricing.ts:9-213
- Codex:  tmp/orca/src/main/codex-usage/codex-model-pricing.ts:1-232,
          tmp/orca/src/main/codex-usage/codex-usage-cost-estimate.ts:13-54

The cost is an estimate of what the tokens would cost through the API ("Est. API-equivalent
cost" in orca's pane); a subscription is not billed this way. A model with no entry stays
unpriced (None) rather than guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ClaudeRates:
    input: float
    output: float
    cache_read: float
    cache_write: float  # 5 minute cache writes
    cache_write_1h: float
    long_threshold: int | None = None
    long: ClaudeRates | None = None


_SONNET_4_LONG = ClaudeRates(6, 22.5, 0.6, 7.5, 12)
_FABLE_5_2 = ClaudeRates(8, 40, 0.2, 10, 16)
_FABLE_5_1 = ClaudeRates(10, 50, 0.25, 12.5, 20)
_FABLE_5 = ClaudeRates(10, 50, 1, 12.5, 20)
_OPUS_4X = ClaudeRates(5, 25, 0.5, 6.25, 10)
_OPUS_4 = ClaudeRates(15, 75, 1.5, 18.75, 30)
_SONNET = ClaudeRates(3, 15, 0.3, 3.75, 6)

# claude-model-pricing.ts:56-123. Unknown versions stay unpriced until added.
CLAUDE_PRICING: dict[str, ClaudeRates] = {
    "claude-fable-5-2": _FABLE_5_2,
    "claude-mythos-5-2": _FABLE_5_2,
    "claude-fable-5-1": _FABLE_5_1,
    "claude-mythos-5-1": _FABLE_5_1,
    "claude-fable-5": _FABLE_5,
    "claude-mythos-5": _FABLE_5,
    "claude-opus-5-5": ClaudeRates(4, 20, 0.2, 5, 8),
    "claude-opus-5": _OPUS_4X,
    "claude-sonnet-5-5": ClaudeRates(2, 10, 0.1, 2.5, 4),
    "claude-sonnet-5": ClaudeRates(2, 10, 0.2, 2.5, 4),
    "claude-opus-4-8": _OPUS_4X,
    "claude-opus-4-7": _OPUS_4X,
    "claude-opus-4-6": _OPUS_4X,
    "claude-opus-4-5": _OPUS_4X,
    "claude-opus-4-1": _OPUS_4,
    "claude-opus-4": _OPUS_4,
    "claude-sonnet-4-6": _SONNET,
    "claude-sonnet-4-5": ClaudeRates(3, 15, 0.3, 3.75, 6, 200_000, _SONNET_4_LONG),
    "claude-sonnet-4": ClaudeRates(3, 15, 0.3, 3.75, 6, 200_000, _SONNET_4_LONG),
    "claude-sonnet-3-7": _SONNET,
    "claude-sonnet-3-5": _SONNET,
    "claude-haiku-5-5": ClaudeRates(
        0.1, 0.5, 0.01, 0.125, 0.2, 100_000, ClaudeRates(0.5, 2.5, 0.05, 0.625, 1)
    ),
    "claude-haiku-4-5": ClaudeRates(1, 5, 0.1, 1.25, 2),
    "claude-haiku-3-5": ClaudeRates(0.8, 4, 0.08, 1, 1.6),
    "claude-haiku-3": ClaudeRates(0.25, 1.25, 0.03, 0.3, 0.5),
}

# claude-model-pricing.ts:125-129: opaque ids with no version in them
_CLAUDE_ALIASES = {
    "model_placeholder_m26": "claude-opus-4-6",
    "model_placeholder_m35": "claude-sonnet-4-6",
}
_FAMILIES = "fable|mythos|opus|sonnet|haiku"
# claude-model-pricing.ts:131-139: no date stamps or -1m suffixes as a minor version; and the
# old version-first ids (claude-3-5-sonnet-20241022)
_FAMILY_FIRST = re.compile(
    rf"(?:^|[^a-z])(?P<family>{_FAMILIES})-(?P<major>\d{{1,2}})"
    rf"(?:-(?P<minor>\d{{1,2}})(?![0-9a-z]))?(?![0-9])"
)
_VERSION_FIRST = re.compile(
    rf"(?:^|[^0-9a-z])(?P<major>\d{{1,2}})(?:-(?P<minor>\d{{1,2}}))?-(?P<family>{_FAMILIES})(?![a-z])"
)


def claude_model_key(model: str | None) -> str | None:
    """claude-model-pricing.ts:141-161 (parseModelKey, normalizeModelForPricing)."""
    if not model:
        return None
    lower = model.lower().strip()
    key = _CLAUDE_ALIASES.get(lower)
    if key is None:
        text = lower.replace(".", "-")
        m = _FAMILY_FIRST.search(text) or _VERSION_FIRST.search(text)
        if not m:
            return None
        minor = m.group("minor")
        key = f"claude-{m.group('family')}-{m.group('major')}"
        if minor is not None and minor != "0":
            key += f"-{minor}"
    return key if key in CLAUDE_PRICING else None


def claude_long_context(model: str | None, input_: int, cache_read: int, cache_write: int) -> bool:
    """The whole request is billed at the long-context rates when its prompt is over the model's
    threshold (claude-model-pricing.ts:188-195)."""
    key = claude_model_key(model)
    if key is None:
        return False
    threshold = CLAUDE_PRICING[key].long_threshold
    return threshold is not None and input_ + cache_read + cache_write > threshold


def claude_cost(
    model: str | None,
    *,
    input_: int,
    output: int,
    cache_read: int,
    cache_write: int,
    cache_write_1h: int = 0,
    long_context: bool = False,
) -> float | None:
    """claude-model-pricing.ts:175-213 for one request."""
    key = claude_model_key(model)
    if key is None:
        return None
    rates = CLAUDE_PRICING[key]
    if long_context and rates.long is not None:
        rates = rates.long
    write_1h = min(max(cache_write_1h, 0), cache_write)
    return (
        input_ * rates.input
        + output * rates.output
        + cache_read * rates.cache_read
        + (cache_write - write_1h) * rates.cache_write
        + write_1h * rates.cache_write_1h
    ) / 1_000_000


# ------------------------------------------------------------------ codex


@dataclass(frozen=True)
class CodexRates:
    input: float
    cached_input: float
    output: float
    long: CodexRates | None = None


CODEX_LONG_CONTEXT_THRESHOLD = 272_000  # codex-model-pricing.ts:7


def _tiered(i: float, c: float, o: float, li: float, lc: float, lo: float) -> CodexRates:
    return CodexRates(i, c, o, CodexRates(li, lc, lo))


# codex-model-pricing.ts:9-105
CODEX_PRICING: dict[str, CodexRates] = {
    "gpt-5": CodexRates(1.25, 0.125, 10),
    "gpt-5.1": CodexRates(1.25, 0.125, 10),
    "gpt-5.1-codex": CodexRates(1.25, 0.125, 10),
    "gpt-5.1-codex-max": CodexRates(1.25, 0.125, 10),
    "gpt-5.2": CodexRates(1.75, 0.175, 14),
    "gpt-5.2-pro": CodexRates(21, 21, 168),
    "gpt-5.2-codex": CodexRates(1.75, 0.175, 14),
    "gpt-5.3": CodexRates(1.75, 0.175, 14),
    "gpt-5.3-codex": CodexRates(1.75, 0.175, 14),
    "gpt-5.3-codex-spark": CodexRates(1.75, 0.175, 14),
    "gpt-5.4-mini": CodexRates(0.75, 0.075, 4.5),
    "gpt-5.4-nano": CodexRates(0.2, 0.02, 1.25),
    "gpt-5.4-pro": _tiered(30, 30, 180, 60, 60, 270),
    "gpt-5.4": _tiered(2.5, 0.25, 15, 5, 0.5, 22.5),
    "gpt-5.5-pro": _tiered(30, 30, 180, 60, 60, 270),
    "gpt-5.5": _tiered(5, 0.5, 30, 10, 1, 45),
    "gpt-5.6-sol": _tiered(4, 0.4, 20, 8, 0.8, 30),
    "gpt-5.6-terra": _tiered(2, 0.2, 12, 4, 0.4, 18),
    "gpt-5.6-luna": _tiered(0.2, 0.02, 1.2, 0.4, 0.04, 1.8),
    "gpt-6-astra": _tiered(10, 1, 50, 20, 2, 75),
    "gpt-6-sol": _tiered(2, 0.2, 10, 4, 0.4, 15),
    "gpt-6.1-sol": _tiered(2, 0.1, 10, 4, 0.2, 15),
    "gpt-6.1-terra": _tiered(1, 0.05, 5, 2, 0.1, 7.5),
    "gpt-6.2-astra": _tiered(8, 0.4, 40, 16, 0.8, 60),
    "gpt-6.2-sol": _tiered(2, 0.1, 10, 4, 0.2, 15),
    "gpt-6-luna": _tiered(0.1, 0.01, 0.5, 0.2, 0.02, 0.75),
}

_TIERS = ("minimal", "low", "medium", "high", "xhigh", "auto", "none")
_PAREN_TIERS = (*_TIERS, "max", "ultra")
_DATED = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_PAREN = re.compile(r"^(.*)\(([^()]*)\)$")
# codex-model-pricing.ts:150-224, in its order: the longer name first. True: a longer name that
# starts with it and a dash is the same model; False: only the exact name.
_CODEX_FAMILIES: tuple[tuple[str, bool], ...] = (
    ("gpt-5.1-codex-max", True),
    ("gpt-5.1-codex", True),
    ("gpt-5.1", True),
    ("gpt-5.2-pro", True),
    ("gpt-5.2-codex", True),
    ("gpt-5.2", True),
    ("gpt-5.3-codex-spark", True),
    ("gpt-5.3-codex", True),
    ("gpt-5.3", True),
    ("gpt-5.4-mini", True),
    ("gpt-5.4-nano", True),
    ("gpt-5.4-pro", True),
    ("gpt-5.4", True),
    ("gpt-5.5-pro", True),
    ("gpt-5.5", True),
    ("gpt-5.6-sol", True),
    ("gpt-5.6-terra", True),
    ("gpt-5.6-luna", True),
    ("gpt-6.1-terra", False),
    ("gpt-6.2-astra", False),
    ("gpt-6.2-sol", False),
    ("gpt-6-astra", True),
    ("gpt-6-sol", True),
    ("gpt-6.1-sol", True),
    ("gpt-6-luna", True),
)


def codex_model_key(model: str | None) -> str | None:
    """codex-model-pricing.ts:107-232 (normalizeModelForPricing)."""
    if not model:
        return None
    lower = model.lower().strip()
    m = _PAREN.match(lower)
    if m:  # "gpt-5.5 (high)": only a reasoning tier may sit in the parentheses
        if m.group(2).strip() not in _PAREN_TIERS:
            return None
        lower = m.group(1).strip()
    if not lower:
        return None
    for _ in range(4):  # "-high", "-xhigh" ... ; a name ending in "-max" keeps it
        tier = next((t for t in _TIERS if lower.endswith(f"-{t}")), None)
        if tier is None:
            break
        lower = lower[: -len(tier) - 1]
    name = _DATED.sub("", lower)
    if name in ("gpt-5", "gpt-5-codex"):
        return "gpt-5"
    for family, prefix in _CODEX_FAMILIES:
        if name == family or (prefix and name.startswith(family + "-")):
            return family
    if name == "gpt-5.6":  # the exact alias only, so a later cheaper variant is not priced as Sol
        return "gpt-5.6-sol"
    return None


def codex_cost(
    model: str | None,
    *,
    input_: int,
    cached_input: int,
    output: int,
    long_context: bool = False,
) -> float | None:
    """codex-usage-cost-estimate.ts:13-54 for one request. Cached tokens are part of input."""
    key = codex_model_key(model)
    if key is None:
        return None
    rates = CODEX_PRICING[key]
    if long_context and rates.long is not None:
        rates = rates.long
    cached = min(max(cached_input, 0), max(input_, 0))
    fresh = max(input_ - cached, 0)
    return (
        fresh * rates.input + cached * rates.cached_input + max(output, 0) * rates.output
    ) / 1_000_000
