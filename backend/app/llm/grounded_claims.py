"""Bounded metric assertions and source-aware sentiment checks; no inference."""
from decimal import Decimal, InvalidOperation
import re

SLOTS = {"1": "content_1", "2": "content_2"}
METRIC = r"(?P<metric>(?:(?:confirmed|public|observed|lifetime) )*(?:views|reach|engagement rate))"
SUBJECT = r"content (?P<slot>[12])"
DIRECTIONAL = (
    re.compile(SUBJECT + r" has (?P<direction>more|higher|fewer|lower|less) " + METRIC + r"(?: than content (?P<other>[12]))?", re.I),
    re.compile(SUBJECT + r" (?P<direction>leads|is ahead) (?:in|on) " + METRIC + r"(?: (?:compared with|over) content (?P<other>[12]))?", re.I),
    re.compile(r"(?P<direction>more|higher|fewer|lower) " + METRIC + r" (?:were|was) recorded for " + SUBJECT, re.I),
    re.compile(r"the " + METRIC + r" (?P<direction>leader) is " + SUBJECT, re.I),
)
COUNT = re.compile(SUBJECT + r" (?:has|received|recorded) (?P<value>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?) (?:confirmed |public |observed )?(?P<count>views|likes|comments|reactions|shares)", re.I)
ACTOR = r"(?:audience|viewers?|people|fans?|users?|watchers?|everyone|comments?|reactions?)"
EMOTION = r"(?:ador(?:e[ds]?|ing)|lov(?:e[ds]?|ing)|hat(?:e[ds]?|ing)|enjoy(?:s|ed)?|prefer(?:s|red)?|dislik(?:e[ds]?|ing)|lik(?:e[ds]?|ing)|satisfied|captivated|positive|negative|happy|angry|bored|delighted|enthusiastic|amused|disappointed)"
SENTIMENT = re.compile(r"\bsentiment\b|\b" + ACTOR + r"\b.{0,70}\b" + EMOTION + r"\b|\b" + EMOTION + r"\b.{0,70}\b" + ACTOR + r"\b", re.I)
UNCERTAINTY = re.compile(r"(?:the (?:available|public|observed) metrics (?:do not|cannot|can't) (?:establish|measure|determine|show) (?:audience )?sentiment|(?:audience )?sentiment (?:is|remains) (?:unknown|unavailable|not assessable)(?: from (?:the )?(?:available|public) metrics)?)", re.I)


def normalized(text):
    return " ".join(text.strip().split()).rstrip(".").casefold()


def sentiment_uncertainty(text):
    # Full-match prevents a disclaimer from laundering a following factual assertion.
    return UNCERTAINTY.fullmatch(normalized(text)) is not None


def _owned_metadata(context, citations, slot):
    decision = context["summary"]["goal_comparison"]
    identity = decision.get(slot) or {}
    content = context["summary"].get(slot) or {}
    if (not identity.get("content_id") or not identity.get("metric_input_revision") or identity.get("project_id") != context["project_id"]
            or identity.get("content_id") != content.get("content_id")):
        return False
    return any(c.source_type == "metadata" and c.project_id == context["project_id"]
               and c.content_id == identity["content_id"] and c.slot == slot
               and c.platform == identity.get("platform")
               and c.evidence_revision == identity.get("metric_input_revision") for c in citations)


def supported_metric_claim(text, context, citations, *, source=None):
    """Accept only a complete bounded assertion matched to current canonical contracts."""
    text = normalized(text)
    count = COUNT.fullmatch(text)
    if count:
        slot = SLOTS[count["slot"]]
        if not _owned_metadata(context, citations, slot):
            return False
        if source is not None and (source.source_type != "metadata" or source.slot != slot):
            return False
        metrics = ((context["summary"].get(slot) or {}).get("scoring") or {}).get("metrics") or {}
        value = metrics.get("counts", {}).get(count["count"])
        if value is None:
            return False
        try:
            return Decimal(count["value"].replace(",", "")) == Decimal(str(value))
        except InvalidOperation:
            return False
    for pattern in DIRECTIONAL:
        match = pattern.fullmatch(text)
        if not match:
            continue
        slot = SLOTS[match["slot"]]
        if source is not None and source.source_type != "metadata":
            return False
        peer = "content_2" if slot == "content_1" else "content_1"
        if match.groupdict().get("other") and SLOTS[match["other"]] != peer:
            return False
        objective = "engagement" if "engagement rate" in match["metric"] else "reach"
        decision = context["summary"]["goal_comparison"]
        dimension = decision.get("objective_decisions", {}).get(objective) or {}
        if (dimension.get("eligibility", {}).get("status") != "eligible"
                or dimension.get("outcome") not in {"content_1", "content_2"}
                or any(not _owned_metadata(context, citations, s) for s in (slot, peer))):
            return False
        winner = dimension.get("winner_slot")
        if winner != dimension["outcome"] or dimension.get("winner_content_id") != decision.get(winner, {}).get("content_id"):
            return False
        values = dimension.get("values", {})
        if any(values.get(s) is None for s in (slot, peer)):
            return False
        lower = match["direction"].lower() in {"fewer", "lower", "less"}
        return (slot != winner) if lower else (slot == winner)
    return False

NUMBER = r"(?P<value>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)"
RATE_NAME = r"(?P<rate>like rate|comment rate|combined interaction rate)"
RATE = re.compile(SUBJECT + r"(?: has (?:a |an )?" + RATE_NAME + " of |'s " + RATE_NAME.replace("?P<rate>", "?P<possessive_rate>") + " is )" + NUMBER + r"\s*(?:%| percent)", re.I)
RATE_DIFFERENCE = re.compile(
    SUBJECT + r"'s " + RATE_NAME + r" is " + NUMBER + r" percentage points? "
    r"(?P<direction>higher|lower) than content (?P<other>[12])(?:'s)?", re.I,
)
RATE_KEYS = {"like rate": "like_rate", "comment rate": "comment_rate", "combined interaction rate": "combined_interaction_rate"}


def _rounded_value(text, value):
    if value is None:
        return False
    try:
        reported = Decimal(text.replace(",", ""))
        actual = Decimal(str(value))
        if reported == actual:
            return True
        digits = -reported.as_tuple().exponent
        return reported.is_finite() and actual.is_finite() and 0 < digits <= 2 and reported == round(actual, digits)
    except (InvalidOperation, ValueError):
        return False


def supported_bound_metric(text, context, sources):
    """Require only the bound metadata references and the policy's original units."""
    if len(text) > 900 or not sources or any(source.source_type != "metadata" for source in sources):
        return False
    summary = context["summary"]
    text = normalized(text)
    slots = {source.slot for source in sources}
    match = RATE.fullmatch(text)
    if match:
        slot = SLOTS[match["slot"]]
        name = RATE_KEYS[match["rate"] or match["possessive_rate"]]
        values = next((i["values"] for i in summary.get("intelligence", {}).get("contents", []) if i["slot"] == slot), {})
        return slots == {slot} and _owned_metadata(context, sources, slot) and _rounded_value(match["value"], values.get(name))
    match = RATE_DIFFERENCE.fullmatch(text)
    if match:
        slot, peer = SLOTS[match["slot"]], SLOTS[match["other"]]
        key = RATE_KEYS[match["rate"]]
        decision = summary.get("intelligence", {}).get("decisions", {}).get(key, {})
        winner = slot if match["direction"] == "higher" else peer
        return (slot != peer and slots == {slot, peer} and all(_owned_metadata(context, sources, s) for s in slots)
                and decision.get("status") == "eligible" and decision.get("outcome") == winner
                and decision.get("units") == "percent" and decision.get("difference") is not None
                and _rounded_value(match["value"], abs(decision["difference"])))
    match = COUNT.fullmatch(text)
    if match:
        slot = SLOTS[match["slot"]]
        return slots == {slot} and supported_metric_claim(text, context, sources, source=sources[0])
    if slots != set(SLOTS.values()):
        return False
    if "engagement rate" in text and summary.get("intelligence"):
        # The current like-rate policy does not establish general engagement.
        return False
    return supported_metric_claim(text, context, sources)
