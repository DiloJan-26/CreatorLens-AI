from collections.abc import Callable
from dataclasses import dataclass, replace
import re
from typing import TypedDict

from app.insights.comparison_models import ComparisonObjective

from app.models.chat import QuestionIntent
from app.schemas.retrieval import RetrievalMode
from app.services.evidence_window import unsupported_verbal_window


SLOTS = ("content_1", "content_2")
SLOT_PATTERN = re.compile(
    r"\b(?:content|video|clip)\s*([12]|one|two)\b|\b(?:the\s+)?(first|second)\s+(?:video|clip|content)\b", re.I,
)
SOURCE_REQUEST = re.compile(
    r"^(?:please )?(?:summari[sz]e|outline|paraphrase|describe|explain|compare|contrast)\b"
    r".{0,85}\b(?:transcripts?|messages?|wording|passages?|advice|recommendations?|mentions?|topics?)\b"
)
BOTH_PATTERN = re.compile(r"\b(?:both|each)\b|\b(?:the\s+)?two\s+(?:videos|clips|transcripts|openings)\b", re.I)
COMPARE_PATTERN = re.compile(r"\b(?:compare|comparison|contrast|versus|vs|difference|which|winner|wins|leads|outperform(?:s|ed)?)\b")
ATTRIBUTION = re.compile(
    r"\b(?:does|did|do)\s+(.{1,80}?)\s+(?:say|suggest|recommend|ask|mention|state|describe|explain|use|advise|connect|tell|name)\b"
    r"|\b(?:said|suggested|recommended|mentioned|stated)\b"
    r"|\b(?:what|which)\b.{0,60}\b(?:advice|message|takeaway)\b"
    r"|\b(?:quote|find\s+(?:the\s+)?passage)\b"
)
CLAUSE = re.compile(
    r"\s*(?:,\s*|\s+and\s+|\s+then\s+|[;?]\s*|[.!]\s+)(?:also\s+)?"
    r"(?=(?:list|show|give|report|tell|explain|summarize|summarise|compare|contrast|suggest|recommend|"
    r"rewrite|draft|identify|describe|outline|how|which|what|why|is|does|did|would|will)\b)", re.I
)
QUOTED = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d')
UNSUPPORTED = re.compile(
    r"\b(?:watch[ -](?:through|time)|completion rate|retention|drop[ -]?off|conversion(?:s| rate| outcomes?)?"
    r"|ctr|click[ -]through(?: rate)?|revenue|impressions|sales|avg\.? view duration|average view duration|roi|a/b test results?|hook (?:effectiveness|performance)"
    r"|(?:measured|predicted) (?:effectiveness|lift|gain|improvement|impact))\b"
)
CAUSAL = re.compile(
    r"\b(?:caus(?:e|es|ed|al)|result(?:ed|s)? from|led to|drove|responsible for|because of|due to|attribut(?:e[ds]?|able)|made|guarantee(?:s|d)?"
    r"|predict(?:ed|s)?|will)\b"
)
OUTCOME = re.compile(r"\b(?:views?|likes?|engagement|retention|watch[ -]time|reach|conversions?|sales|performance|growth)\b")
_CREATIVE_CHANGE = (
    r"(?:hooks?|openings?|intros?|introductions?|calls?[- ]to[- ]action|ctas?|"
    r"edits?|rewrites?|captions?|thumbnails?)"
)
# Causal action questions can name the creative feature as the actor, without using "cause".
_FEATURE_EFFECT = re.compile(
    rf"\b(?:did|does|has|have)\b[^.!?;]{{0,100}}\b{_CREATIVE_CHANGE}\b"
    r"[^.!?;]{0,55}\b(?:increas\w+|decreas\w+|boost\w*|generat\w+|driv\w+|reduc\w+|"
    r"lift\w*|rais\w+|lower\w*|improv\w+|contribut\w+|affect\w*|impact\w*)\b"
)
_FEATURE_CHANGE = re.compile(
    rf"\b(?:increase|decrease|gain|lift|uplift|change|improvement)\b[^.!?;]{{0,115}}\b{_CREATIVE_CHANGE}\b"
    rf"|\b{_CREATIVE_CHANGE}\b[^.!?;]{{0,115}}\b(?:increase|decrease|gain|lift|uplift|improvement)\b"
)
_FORECAST = re.compile(
    r"\b(?:predict\w*|forecast\w*|projected|expected (?:increase|decrease|gain|lift)|(?:can|should) (?:i|we) expect)\b"
    r"|^(?:how (?:many|much)|what|which|by (?:how much|what percentage))\b[^.!?;]{0,110}\b(?:will|would)\b"
    r"|^(?:would|will)\b"
)
CAUSAL_LIMITATION = (
    "This analysis has no measurements that establish a causal effect. "
    "The observed public metrics cannot measure the causal contribution of the change."
)
PREDICTION_LIMITATION = "The available observational evidence cannot predict the requested performance outcome."
DESCRIPTIVE_GAP = re.compile(
    r"\b(?:difference|gap|percentage points?)\b|"
    r"\b(?:by what percent(?:age)?|how (?:much|many))\b[^.!?;]{0,100}\b(?:higher|lower|more|fewer|less)\b"
)
AVAILABILITY = re.compile(
    r"\b(?:missing|unavailable|availability|available|present|exist)\b|\b(?:have|has)\b.{0,28}\b(?:transcript|captions)\b"
)
HOOK = re.compile(r"\b(?:hooks?|openings?|beginning|first (?:few |five |[1-8] )?seconds)\b")
POSSESSIVE_INTRO = re.compile(r"\b(?:its|(?:content|video|clip)\s*[12]['\u2019]s)\s+intro(?:duction)?\b")
OPENING_LOCATION = re.compile(r"\b(?:in|during|at|from|of)\s+(?:the\s+|its\s+)?(?:(?:both|two)\s+)?(?:opening|beginning|intro|first (?:few |five |[1-8] )?seconds)\b")
REFERENCE_PENDING = re.compile(
    r"\b(?:it|its|the other (?:video|clip|one)|the former|the latter|(?:this|that|the same) (?:one|video|clip)|(?:first|second) one)\b"
    r"|\b(?:this|that)[?.! ]*$", re.I,
)
REFERENCE_CLARIFICATION = "Which video do you mean? Please specify Content 1, Content 2, or both."
_SUBJECT_PATTERNS = {
    "opening": re.compile("|".join(pattern.pattern for pattern in (HOOK, OPENING_LOCATION, POSSESSIVE_INTRO))),
    "description": re.compile(r"\bdescriptions?\b"),
    "transcript": re.compile(r"\b(?:transcripts?|captions?)\b"),
    "message": re.compile(r"\bmessages?\b"),
    "call_to_action": re.compile(r"\b(?:calls?[- ]to[- ]action|ctas?)\b"),
}


def operation_subject(message: str) -> str | None:
    text = QUOTED.sub(" ", message.casefold())
    subjects = [name for name, pattern in _SUBJECT_PATTERNS.items() if pattern.search(text)]
    return subjects[0] if len(subjects) == 1 else None

SOURCE_REFERENCE = re.compile(
    r"\b(?:in|from|according to|using)\s+(?:(?:the|its|both)\s+)?(?:content\s*[12]'s\s+)?(description|transcripts?|captions?)\b"
    r"|\b(?:its|(?:content|video|clip)\s*[12]'s)\s+(description|transcript|captions?)\b"
)
SOURCE_FALLBACK = re.compile(
    r"\b(?:use|using)\s+(?:the\s+)?descriptions?\s+if\s+(?:the\s+)?"
    r"(?:captions?|transcripts?)\s+(?:are\s+)?(?:missing|unavailable)\b", re.I,
)
SOURCE_DIRECTIVE = re.compile(
    r"(?:now\s+)?(?:only\s+)?(?:use|read|look at)\s+(?:only\s+)?(?:the\s+)?"
    r"(?P<target>(?:content|video|clip)\s*[12])['\u2019?]s\s+(?P<kind>description|transcript|captions?)\s*(?:only)?",
    re.I,
)
TARGET_DIRECTIVE = re.compile(
    rf"(?:now\s+)?(?:please\s+)?(?:let['\u2019]s\s+)?"
    rf"(?:for|about|switch to|look at|focus on|use)\s+(?P<target>{SLOT_PATTERN.pattern})"
    r"(?:\s+(?:only|instead|from now on))?", re.I,
)
DISCOURSE_START = re.compile(r"^(?:okay|ok|sure|great|thanks|alright)\s*[,;]\s*", re.I)
LINKED_REASON = re.compile(r"^why\s+(?:is|are|was|were|does|do|did|would)\s+(?:that|it|this|they)\b", re.I)
RATIONALE_REQUEST = re.compile(r"^(?:explain|give|show)\s+(?:me\s+)?(?:your|the)\s+(?:reasoning|rationale)[.!?]*$", re.I)
PARTIAL_INSTRUCTION = re.compile(
    r"^(?:tell|show)\s+(?:(?:me|us)\s+)?if\s+(?:you\s+)?(?:only\s+have|have\s+only)\s+one[.!?]?$", re.I,
)
FIRST_SPOKEN = re.compile(r"\bfirst\s+(?:spoken\s+(?:lines?|words?|sentences?)|lines?\s+(?:spoken|said))\b", re.I)
DESCRIPTIVE_TARGET = re.compile(r"\bthe\s+([\w][\w'\u2019 -]{2,65}?)\s+(?:video|clip|episode)\b", re.I)
CREATOR_FIELDS = {
    "creator": re.compile(r"\b(?:creator|channel|author|who (?:made|posted|created|uploaded))\b"),
    "title": re.compile(r"\b(?:title|name of (?:this|the) video)\b"),
    "publication_date": re.compile(r"\b(?:upload date|publication date|when (?:was|did).{1,38}(?:posted|published|upload))\b"),
    "duration_seconds": re.compile(r"\b(?:duration|how long|length)\b"),
}
METRIC_TERMS = re.compile(
    r"(?P<audience_efficiency>\b(?:audience efficiency|views per (?:subscriber|follower|audience))\b)"
    r"|(?P<like_rate>\b(?:like rates?|likes per view|engagement(?: rate)?)\b)"
    r"|(?P<comment_rate>\b(?:comment rates?|comments per view)\b)"
    r"|(?P<likes>\b(?:likes|like count|number of likes)\b)"
    r"|(?P<views>\b(?:views|view count[s]?|reach)\b)"
    r"|(?P<comments>\b(?:comments|comment count)\b)"
    r"|(?P<reactions>\b(?:reactions|reaction count)\b)"
    r"|(?P<shares>\b(?:shares|share count)\b)"
    r"|(?P<subscriber_count>\b(?:subscribers|subscriber count)\b)"
    r"|(?P<follower_count>\b(?:followers|follower count)\b)"
)
RECOMMEND = re.compile(
    r"^(?:please\s+)?(?:suggest|recommend|improve|help me improve|propose|tell me how to)\b|"
    r"\b(?:what|how|which)\s+(?:should|could|can|would|do)\s+(?:i|we|you)\b.{0,36}\b(?:improve|change|test|try|fix|make)\b"
    r"|^what should\b.{0,32}\b(?:improve|change|test)\b|\b(?:recommendations?|suggestions?|improvement ideas?|what to test|test next)\b"
)
REWRITE = re.compile(r"^(?:please\s+|can you\s+|could you\s+)?(?:rewrite|rephrase|draft|write|revise)\b|\b(?:suggest a better|give me a new) (?:opening|hook|caption)\b")
EXACT_WORDING = re.compile(
    r"\b(?:quote|verbatim|exact (?:words?|wording|line|phrase|sentence)|word for word)\b|"
    r"\b(?:what|which)\b.{0,65}\b(?:says?|said|mention(?:s|ed)?|words|wording)\b|"
    r"\b(?:does|did|do)\b.{0,65}\b(?:say|mention|ask|state)\b", re.I,
)
ANALYTICAL_LANGUAGE = re.compile(
    r"\b(?:story(?:telling)?|narrative|framing|communication style|interpret\w*|implications|"
    r"teaching style|approach(?:es)?)\b|"
    r"\b(?:compare|contrast)\b.{0,80}\b(?:explain|present|tell|introduce|teach|structure|strengths?|weaknesses?)\b", re.I,
)
CREATIVE_REQUEST = re.compile(
    r"\b(?:give|show|offer|share)\b.{0,65}\b(?:improvements?|experiments?|(?:better|alternative|different) (?:hook|opening|approach))\b|"
    r"\b(?:recreate|design|build|craft|try|suggest)\b.{0,36}\b(?:better|new|different|another|alternative)\b.{0,26}"
    r"\b(?:hook|opening|approach|strategy|experiment)\b|"
    r"\b(?:give|show|write|draft|craft|propose|include)\b.{0,44}\b(?:example|sample|alternative|original)\b"
    r".{0,26}\b(?:hook|opening|script|rewrite|caption)\b", re.I,
)
GENERAL_DEFINITION = re.compile(r"^(?:what (?:is|are)|define|explain the concept of)\s+", re.I)
PROJECT_DEFINITION = re.compile(r"\b(?:this|that|the|both|each|our|their|its)\s+(?:\w+\s+){0,2}"
                                r"(?:videos?|clips?|comparisons?|hooks?|openings?|transcripts?|metrics?)\b",
                                re.I)
_COUNT_WORDS = dict(zip(
    ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), range(1, 11),
))
_REQUESTED_SUGGESTIONS = re.compile(
    r"\b(?P<count>[1-9][0-9]{0,2}|" + "|".join(_COUNT_WORDS)
    + r")\s+(?:[a-z-]+\s+){0,2}(?:improvements?|suggestions?|recommendations?|ideas?|hooks?|experiments?)\b",
    re.I,
)


@dataclass(frozen=True)
class RequestedOperation:
    action: str
    intent: QuestionIntent
    text: str
    slots: tuple[str, ...]
    fields: tuple[str, ...] = ()
    reference: str | None = None
    comparative: bool = False
    explicit: bool = False
    limitation: str | None = None
    subject: str | None = None
    contextual: bool = False
    requested_source: str | None = None
    description_fallback: bool = False

    @property
    def first_spoken_line(self) -> bool:
        return self.action == "source" and FIRST_SPOKEN.search(self.text) is not None

    @property
    def retrieves(self) -> bool:
        return self.action in {"source", "analysis", "performance", "rewrite"}

    @property
    def requested_suggestions(self) -> int:
        if self.action not in {"suggest", "recommend", "rewrite"}:
            return 0
        match = _REQUESTED_SUGGESTIONS.search(self.text)
        if not match:
            return 1
        count = match["count"].lower()
        return int(count) if count.isdecimal() else _COUNT_WORDS[count]

    @property
    def source_type(self) -> str | None:
        if self.action == "source":
            if self.description_fallback:
                return None
            if self.requested_source:
                return self.requested_source
            reference = SOURCE_REFERENCE.search(self.text.casefold().replace("\u2019", "'"))
            if reference:
                return "description" if "description" in reference.groups() else "transcript"
        return None


@dataclass(frozen=True)
class ReferenceBinding:
    text: str
    slots: tuple[str, ...]
    reference: str | None = None
    subject: str | None = None
    limitation: str | None = None


@dataclass(frozen=True)
class ResolvedRequest:
    operations: tuple[RequestedOperation, ...]
    original_question: str | None = None
    history_messages_inspected: int = 0
    resumed: bool = False

    @property
    def contextual(self) -> bool:
        return self.resumed or any(op.contextual for op in self.operations)

    @property
    def effective_question(self) -> str:
        return " ".join(op.text for op in self.operations) if self.contextual else self.original_question or self.primary.text

    @property
    def analytical(self) -> RequestedOperation | None:
        return next((op for op in self.operations if op.retrieves), None)

    @property
    def flexible(self) -> bool:
        substantive = [op for op in self.operations if op.action != "limit"]
        return (len(substantive) > 1
                or any(op.action in {"general", "suggest", "analysis"}
                       or len(op.fields) > 1 and op.action == "metric_comparison"
                       or op.action == "source" and re.search(
                           r"\b(?:storytelling|framing|communication style|interpret|implications)\b", op.text, re.I,
                       ) for op in substantive))

    @property
    def generates(self) -> bool:
        return any(op.retrieves or op.action in {"general", "recommend", "suggest"} for op in self.operations)

    @property
    def primary(self) -> RequestedOperation:
        return self.analytical or self.operations[0]

    @property
    def scoped_slots(self) -> tuple[str, ...]:
        return tuple(slot for slot in SLOTS if any(slot in op.slots for op in self.operations))

    @property
    def authority_query(self) -> str:
        comparison = next((op for op in self.operations if op.action == "metric_comparison"), None)
        if comparison:
            return comparison.text
        if self.primary.action == "source":
            return "opening" if self.primary.intent == "hook_analysis" else ""
        return self.primary.text if not self.primary.limitation else ""


class RetrievalPlan(TypedDict):
    mode: RetrievalMode
    use_structured_metadata: bool
    retrieve: bool
    source_type: str | None
    platform: str | None
    slot: str | None
    top_k: int
    multi_source: bool


def _slot(match: re.Match) -> str:
    return "content_1" if (match[1] or match[2]) in {"1", "one", "first"} else "content_2"


def _scope(text: str) -> tuple[tuple[str, ...], str | None, bool]:
    matches = list(SLOT_PATTERN.finditer(text))
    slots = tuple(dict.fromkeys(_slot(match) for match in matches))
    if len(slots) == 2:
        for match in matches:
            if re.search(r"\b(?:using|based on|like|from)\s+(?:the\s+)?$", text[:match.start()]):
                ref = _slot(match)
                return tuple(slot for slot in slots if slot != ref), ref, True
    if len(slots) == 2 or not slots and BOTH_PATTERN.search(text):
        return SLOTS, None, True
    return slots or SLOTS, None, bool(slots)


def _limitation(text: str, reason: str, slots: tuple[str, ...] = ()) -> RequestedOperation:
    return RequestedOperation("limit", "general", text, slots, limitation=reason)


def _classify(text: str) -> tuple[str, QuestionIntent, tuple[str, ...], bool, str | None]:
    if unsupported_verbal_window(text):
        return "limit", "general", (), False, (
            "I can supply timed transcript evidence for the opening interval, but cannot verify a specific later point or interval."
        )
    source = ATTRIBUTION.search(text)
    attributed = bool(source and (not source[1] or source[1].strip() not in {"you", "i", "we"}))
    fields = tuple(dict.fromkeys(match.lastgroup for match in METRIC_TERMS.finditer(text)))
    comparison = bool(COMPARE_PATTERN.search(text) or fields and DESCRIPTIVE_GAP.search(text))
    literal = FIRST_SPOKEN.search(text) or EXACT_WORDING.search(text)
    if (not fields and not literal and not comparison and GENERAL_DEFINITION.match(text)
            and not REFERENCE_PENDING.search(text)
            and not SLOT_PATTERN.search(text) and not PROJECT_DEFINITION.search(text)
            and not re.search(r"\b(?:metric|analytics)\b", text)):
        return "general", "general", (), False, None
    if not literal and CREATIVE_REQUEST.search(text) and not UNSUPPORTED.search(text) and not CAUSAL.search(text):
        return "recommend", "improvement_suggestions", (), False, None
    if (not literal and not fields and not UNSUPPORTED.search(text) and not CAUSAL.search(text)
            and (ANALYTICAL_LANGUAGE.search(text) or HOOK.search(text) and re.search(r"\b(?:better|stronger|weaker)\b", text))):
        return "analysis", "hook_analysis" if HOOK.search(text) else "content_summary", (), comparison or bool(re.search(r"\bthan\b", text)), None
    if (attributed or SOURCE_REQUEST.search(text) or re.search(r"\bwhat (?:it|they) (?:says?|shows?|explains?)\b", text)) and not (
        AVAILABILITY.search(text) and re.search(r"^(?:is|are|has|do we have)\b", text)
    ):
        intent = "hook_analysis" if OPENING_LOCATION.search(text) or HOOK.search(text) and re.search(r"\b(?:quote|words|phrases?)\b", text) else "content_summary"
        return "source", intent, (), comparison, None
    outcome = bool(fields or OUTCOME.search(text))
    forecast = (outcome or _FEATURE_CHANGE.search(text)) and _FORECAST.search(text) and not RECOMMEND.search(text)
    if forecast:
        return "limit", "general", (), False, PREDICTION_LIMITATION
    if (outcome and _FEATURE_EFFECT.search(text)
            or (outcome or _FEATURE_CHANGE.search(text)) and CAUSAL.search(text)):
        return "limit", "general", (), False, CAUSAL_LIMITATION
    if UNSUPPORTED.search(text):
        if re.match(r"^(?:what (?:is|does)|define|explain (?:what|the concept of))\b", text) and not re.search(
            r"\b(?:content [12]|video|clip|comparison|our|their|its|recorded|measured|have|for)\b", text,
        ):
            return "general", "general", (), False, None
        return "limit", "general", (), False, (
            "This analysis contains public metrics and source wording. It has no measurements for the requested outcome or causal effect."
        )
    if AVAILABILITY.search(text) and (fields or re.search(r"\b(?:data|metadata|transcripts?|captions?|descriptions?|sources?|evidence|fields?)\b", text)):
        return "availability", "metadata_missing", fields, False, None
    if REWRITE.search(text):
        return "rewrite", "rewrite_request", (), False, None
    if RECOMMEND.search(text):
        return "recommend", "improvement_suggestions", (), False, None
    if re.search(r"\b(?:real winner|overall winner|current .{0,35}decision|(?:who|which).{0,40}\b(?:wins?|leads?|performed better|performs better)|(?:which|who).{0,40}\bcreative (?:execution|quality))\b", text) and not fields:
        return "metric_comparison", "performance_reasoning", (), True, None
    if FIRST_SPOKEN.search(text) and not fields:
        return "source", "content_summary", (), comparison, None
    if not fields and (HOOK.search(text) or OPENING_LOCATION.search(text) or POSSESSIVE_INTRO.search(text)):
        return "source", "hook_analysis", (), comparison, None
    analytical = re.search(r"^(?:why|explain why|what (?:might|could))\b|\b(?:perform(?:ed|s)?|outperform(?:ed|s)?)\b", text)
    if fields and analytical and not comparison:
        return "performance", "performance_reasoning", fields, comparison or bool(re.search(r"\b(?:better|stronger|than)\b", text)), None
    if not fields and re.search(r"\b(?:show|give|list|report|what are)\b.{0,50}\b(?:public )?metrics\b", text):
        return "metric", "metrics", ("views", "likes", "comments"), False, None
    if not fields and re.search(r"\b(?:what is|give|show)\b.{0,40}\b(?:metric|analytics)\b", text):
        return "limit", "general", (), False, "That metric is outside the public evidence collected for this comparison."
    if fields:
        creators = all(field in {"subscriber_count", "follower_count"} for field in fields)
        return ("metric_comparison" if comparison else "metric"), ("creator_info" if creators else "metrics"), fields, comparison, None
    if re.search(r"\b(?:score|strengths|weaknesses|insight summary|creative quality)\b", text):
        return "overview", "insight_summary", (), comparison, None
    if re.search(r"\b(?:performance|outperform(?:ed|s)?|perform(?:ed|s)? better)\b", text):
        return "performance", "performance_reasoning", (), comparison or " than " in text, None
    creator = tuple(name for name, pattern in CREATOR_FIELDS.items() if pattern.search(text))
    if creator:
        return "metric", "creator_info", creator, False, None
    if re.match(r"^what can the\b", text) or re.search(
        r"\b(?:summari[sz]e|storytelling|transcripts?|descriptions?|passages?|evidence|content [12]|"
        r"(?:the|this|that|first|second|both|each)\s+(?:introductory\s+)?(?:videos?|clips?))\b", text,
    ):
        return "source", "content_summary", (), comparison, None
    return "general", "general", (), False, None


def _request_parts(message: str) -> tuple[list[str], str | None, str | None]:
    message = DISCOURSE_START.sub("", message)
    unquoted = QUOTED.sub(lambda match: " " * len(match[0]), message)
    boundaries = list(CLAUSE.finditer(unquoted))
    if boundaries and re.fullmatch(r"(?:for|about|regarding|as for|in|on)\s+[^,;?!]+", unquoted[:boundaries[0].start()], re.I):
        boundaries.pop(0)
    starts = [0, *(match.end() for match in boundaries)]
    ends = [*(match.start() for match in boundaries), len(message)]
    parts = [message[start:end].strip(" ,;") for start, end in zip(starts, ends)]
    target, source_kind = None, None
    if len(parts) > 1:
        directive = SOURCE_DIRECTIVE.fullmatch(parts[0].rstrip(".?!"))
        scope_directive = TARGET_DIRECTIVE.fullmatch(parts[0].rstrip(".?!"))
        if directive:
            target = directive["target"]
            source_kind = "description" if directive["kind"].casefold() == "description" else "transcript"
        elif scope_directive:
            target = scope_directive["target"]
        if target:
            parts.pop(0)
    if len(parts) == 2 and (
        (LINKED_REASON.match(parts[1]) and not (UNSUPPORTED.search(parts[1]) or OUTCOME.search(parts[1])))
        or RATIONALE_REQUEST.fullmatch(parts[1])
        or (PARTIAL_INSTRUCTION.fullmatch(parts[1]) and (BOTH_PATTERN.search(parts[0]) or COMPARE_PATTERN.search(parts[0])))
    ) and _classify(parts[0].casefold())[0] in {"source", "analysis"}:
        parts = [", and ".join(parts)]
    return parts, target, source_kind


def resolve_request(
    message: str, *,
    bind_reference: Callable[[str, tuple[RequestedOperation, ...]], ReferenceBinding | None] | None = None,
) -> ResolvedRequest:
    parts, directive_target, directive_kind = _request_parts(message)
    if not any(parts):
        return ResolvedRequest((_limitation(message, "Enter a question to continue."),))
    operations = []
    for part in parts:
        if not operations and directive_target:
            target_slots, _, _ = _scope(directive_target.casefold())
            clause_slots, _, clause_explicit = _scope(QUOTED.sub(" ", part.casefold()))
            if clause_explicit and clause_slots != target_slots:
                operations.append(_limitation(part, REFERENCE_CLARIFICATION))
                continue
        text = " ".join(part.casefold().replace("\u2019", "'").split())
        fallback = SOURCE_FALLBACK.search(text) is not None
        action, intent, fields, compare, limitation = _classify(SOURCE_FALLBACK.sub("", text))
        if not operations and directive_target:
            # Keep the clause as the operation. The preceding selection supplies its scope.
            part = f"For Content {target_slots[0][-1]}, {part}"
            text = f"for content {target_slots[0][-1]}, {text}"
        local_general_reference = action == "general" and re.search(r"\b(?:and|or) its\b", text)
        bound = bind_reference(part, tuple(operations)) if bind_reference and not limitation and not local_general_reference else None
        if bound:
            if bound.limitation:
                operations.append(_limitation(part, bound.limitation, bound.slots))
                continue
            part = bound.text
            text = " ".join(part.casefold().replace("\u2019", "'").split())
            action, intent, fields, compare, limitation = _classify(SOURCE_FALLBACK.sub("", text))
        scope_text = QUOTED.sub(" ", text)
        slots, reference, explicit = _scope(scope_text)
        if operations and re.search(r"\b(?:actual numbers|these metrics|those metrics)\b", text):
            prior_metrics = next((op for op in reversed(operations) if op.fields), None)
            if prior_metrics and not fields:
                if re.search(r"\b(?:conclude|infer|tell us|interpret)\b", text):
                    operations.append(_limitation(part, "These public snapshots compare reported performance. They cannot establish why either video performed differently, retention, or other private analytics."))
                continue
        if limitation:
            if not explicit and operations and operations[-1].explicit and limitation in {CAUSAL_LIMITATION, PREDICTION_LIMITATION}:
                slots = operations[-1].slots
            operations.append(_limitation(part, limitation, slots))
            fields = tuple(dict.fromkeys(match.lastgroup for match in METRIC_TERMS.finditer(text)))
            if fields and re.search(r"\b(?:compare|show|report|list)\b", text) and UNSUPPORTED.search(text) and not CAUSAL.search(text) and not _FORECAST.search(text):
                operations.append(RequestedOperation(
                    "metric_comparison" if len(slots) == 2 and COMPARE_PATTERN.search(text) else "metric",
                    "metrics", part, slots, fields, explicit=explicit,
                ))
            continue
        attribution = ATTRIBUTION.search(scope_text)
        if action == "source" and attribution and attribution[1]:
            subject_slots, _, subject_explicit = _scope(attribution[1])
            if subject_explicit:
                slots, reference, explicit = subject_slots, None, True
        if bound:
            slots, reference, explicit = bound.slots, bound.reference, True
        if action == "general" and explicit:
            action, intent = "source", "content_summary"
        if not explicit and operations and not compare and action != "limit":
            previous = operations[-1]
            if previous.explicit or previous.comparative and not REFERENCE_PENDING.search(scope_text):
                slots, explicit = previous.slots, previous.explicit
        if not explicit and not compare and not local_general_reference and REFERENCE_PENDING.search(scope_text):
            operations.append(_limitation(part, REFERENCE_CLARIFICATION))
            continue
        compare = len(slots) == 2 and (compare or explicit and action in {"source", "analysis", "performance"})
        if action == "metric_comparison" and not compare:
            action = "metric" if fields else "overview"
        operations.append(RequestedOperation(
            action, intent, part, slots, fields, reference, compare, explicit,
            subject=bound.subject if bound else operation_subject(part),
            contextual=bool(bound or directive_target and not operations),
            requested_source=directive_kind if not operations else None,
            description_fallback=fallback and action == "source",
        ))
    if len(operations) == 2:
        a, b = operations
        if a.action == b.action == "metric" and a.slots == b.slots:
            return ResolvedRequest((replace(a, fields=tuple(dict.fromkeys(a.fields + b.fields)), contextual=a.contextual or b.contextual),), original_question=message)
    return ResolvedRequest(tuple(operations), original_question=message)


def bind_descriptive_targets(request, contents, source_evidence):
    """Resolve an explicit named clip from current public metadata, or ask which one."""
    operations = []
    for operation in request.operations:
        text = QUOTED.sub(" ", operation.text).casefold()
        creators = tuple(dict.fromkeys(
            item["slot"] for item in contents if item.get("creator")
            and re.search(r"(?<!\w)" + re.escape(item["creator"].casefold()) + r"(?!\w)", text)
        ))
        if len(creators) == 1 and not SLOT_PATTERN.search(text) and operation.action != "limit":
            operation = replace(operation, slots=creators, explicit=True, comparative=False)
        if operation.action in {"general", "overview"} and (
            creators or operation.action == "general" and (operation.explicit or operation.comparative)
            or operation.action == "overview" and "storytelling" in text
        ):
            operation = replace(operation, action="source", intent="content_summary",
                                comparative=(len(operation.slots) == 2 and len(creators) == 2) or operation.comparative)
        if operation.action == "recommend" and not creators and not operation.explicit and not re.search(
            r"\b(?:this|these|the first|the second|both|each|the)\s+(?:videos?|clips?|comparisons?|openings?|hooks?)\b",
            text,
        ):
            operation = replace(operation, action="general", intent="general", slots=())
        elif operation.action == "recommend":
            operation = replace(operation, action="suggest", explicit=True)
        if operation.action == "general":
            operation = replace(operation, slots=())
        match = DESCRIPTIVE_TARGET.search(operation.text) if not operation.explicit and not operation.comparative else None
        if not match or operation.action not in {"metric", "availability", "source", "analysis", "performance"}:
            operations.append(operation)
            continue
        words = _identity_words(match[1])
        if not words:
            operations.append(operation)
            continue
        matches = []
        for item in contents:
            title = _identity_words(item.get("title") or "")
            description = source_evidence.get(item["slot"], {}).get("description")
            body = _identity_words(description[1]) if description else set()
            if words <= title or words & title and words <= body:
                matches.append(item["slot"])
        operations.append(
            replace(operation, slots=(matches[0],), explicit=True) if len(matches) == 1
            else _limitation(operation.text, REFERENCE_CLARIFICATION)
        )
    return replace(request, operations=tuple(operations))


def _identity_words(text: str) -> set[str]:
    return {word.removesuffix("s") for word in re.findall(r"[a-z]{3,}", text.casefold())
            if word not in {"first", "second", "one", "two", "other", "this", "that", "same", "the", "and", "for"}}


def classify_question(message: str) -> QuestionIntent:
    return resolve_request(message).primary.intent


def plan_operation(operation: RequestedOperation) -> RetrievalPlan:
    mode, top_k = RetrievalMode.METRIC_DIRECT, 4
    if operation.retrieves:
        if operation.intent in {"hook_analysis", "rewrite_request"}:
            mode, top_k = RetrievalMode.HOOK_FOCUSED, 10
        elif operation.intent == "performance_reasoning" or operation.comparative and re.search(r"\bcompare\b", operation.text, re.I):
            mode, top_k = RetrievalMode.BALANCED_COMPARE, 12
        else:
            mode = RetrievalMode.TRANSCRIPT_DEEP
            top_k = 6 if operation.intent == "content_summary" and not operation.comparative else 8
    platform = None
    if operation.retrieves and mode == RetrievalMode.TRANSCRIPT_DEEP:
        platforms = [name for name in ("instagram", "youtube", "facebook") if re.search(rf"\b{name}\b", operation.text, re.I)]
        if len(platforms) == 1 and not ATTRIBUTION.search(operation.text.casefold()):
            platform = platforms[0]
    return dict(mode=mode, top_k=top_k, retrieve=operation.retrieves, use_structured_metadata=True, source_type=operation.source_type,
                platform=platform, slot=operation.slots[0] if len(operation.slots) == 1 else None,
                multi_source=operation.comparative)


def get_retrieval_plan(intent: QuestionIntent, message: str) -> RetrievalPlan:
    return plan_operation(resolve_request(message).primary)


def parse_target_reference_slots(message: str) -> tuple[str | None, str | None]:
    slots, reference, _ = _scope(QUOTED.sub(" ", message.casefold()))
    return slots[0] if len(slots) == 1 else None, reference


def is_canonical_direct_question(message: str, intent: str) -> bool:
    return resolve_request(message).analytical is None


def resolve_comparison_objective(message: str, selected=None):
    """Explicit question dimension wins; otherwise retain the caller's selection."""
    text=" ".join(message.casefold().split())
    dimensions=[]
    if re.search(r"\b(reach|views|exposure)\b",text):dimensions.append('reach')
    if re.search(r"\b(engagement|interaction|like rate|comment rate)\b",text):dimensions.append('engagement')
    if re.search(r"\b(creative|creativity|hook|opening)\b",text):dimensions.append('creative_quality')
    if re.search(r"\b(balanced|overall|real winner)\b",text):return ComparisonObjective.BALANCED
    if len(set(dimensions))==1:return ComparisonObjective(dimensions[0])
    return ComparisonObjective(selected or 'balanced')
