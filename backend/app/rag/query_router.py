from collections.abc import Callable
from dataclasses import dataclass, replace
import re
from typing import TypedDict

from app.insights.comparison_models import ComparisonObjective

from app.models.chat import QuestionIntent
from app.schemas.retrieval import RetrievalMode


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
    r"\b(?:does|did|do)\s+(.{1,80}?)\s+(?:say|suggest|recommend|ask|mention|state|describe|use|advise|connect|tell|name)\b"
    r"|\b(?:said|suggested|recommended|mentioned|stated)\b"
    r"|\b(?:what|which)\b.{0,60}\b(?:advice|message|takeaway)\b"
    r"|\b(?:quote|find\s+(?:the\s+)?passage)\b"
)
CLAUSE = re.compile(
    r"\s*(?:,\s*|\s+and\s+|\s+then\s+|[;?]\s*|[.!]\s+)(?:also\s+)?"
    r"(?=(?:list|show|give|report|tell|explain|summarize|summarise|compare|contrast|suggest|recommend|"
    r"rewrite|draft|how|which|what|why|is|does)\b)", re.I
)
QUOTED = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d')
UNSUPPORTED = re.compile(
    r"\b(?:watch[ -](?:through|time)|completion rate|retention|drop[ -]?off|conversion(?:s| rate| outcomes?)?"
    r"|ctr|click[ -]through(?: rate)?|revenue|impressions|sales|avg\.? view duration|average view duration|roi|a/b test results?|hook (?:effectiveness|performance)"
    r"|(?:measured|predicted) (?:effectiveness|lift|gain|improvement|impact))\b"
)
CAUSAL = re.compile(
    r"\b(?:caus(?:e|es|ed|al)|result(?:ed|s) from|led to|drove|responsible for|made|guarantee(?:s|d)?"
    r"|predict(?:ed|s)?|will)\b"
)
OUTCOME = re.compile(r"\b(?:views?|likes?|engagement|retention|watch[ -]time|reach|conversions?|sales|performance|growth)\b")
AVAILABILITY = re.compile(
    r"\b(?:missing|unavailable|availability|available|present|exist)\b|\b(?:have|has)\b.{0,28}\b(?:transcript|captions)\b"
)
HOOK = re.compile(r"\b(?:hooks?|openings?|beginning|intro(?:duction)?|first (?:few |five |[1-8] )?seconds)\b")
OPENING_LOCATION = re.compile(r"\b(?:in|during|at|from|of)\s+(?:the\s+|its\s+)?(?:(?:both|two)\s+)?(?:opening|beginning|intro|first (?:few |five |[1-8] )?seconds)\b")
OUT_OF_SCOPE = re.compile(r"^(?:hello|hi|hey|thanks|thank you|help|what can you do)[!.?]*$|\b(?:write (?:me )?a (?:python|javascript)|weather forecast)\b")
REFERENCE_PENDING = re.compile(
    r"\b(?:it|its|the other (?:video|clip|one)|the former|the latter|(?:this|that|the same) (?:one|video|clip)|(?:first|second) one)\b"
    r"|\b(?:this|that)[?.! ]*$", re.I,
)
REFERENCE_CLARIFICATION = "Which video do you mean? Please specify Content 1, Content 2, or both."
_SUBJECT_PATTERNS = {
    "opening": HOOK,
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
    r"|\b(?:content|video|clip)\s*[12]'s\s+(description|transcript|captions?)\b"
)
CREATOR_FIELDS = {
    "creator": re.compile(r"\b(?:creator|channel|author|who (?:made|posted|created|uploaded))\b"),
    "title": re.compile(r"\b(?:title|name of (?:this|the) video)\b"),
    "publication_date": re.compile(r"\b(?:upload date|publication date|when (?:was|did).{1,38}(?:posted|published|upload))\b"),
    "duration_seconds": re.compile(r"\b(?:duration|how long|length)\b"),
}
METRIC_TERMS = re.compile(
    r"(?P<audience_efficiency>\b(?:audience efficiency|views per (?:subscriber|follower|audience))\b)"
    r"|(?P<like_rate>\b(?:like rate|likes per view|engagement(?: rate)?)\b)"
    r"|(?P<comment_rate>\b(?:comment rate|comments per view)\b)"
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

    @property
    def retrieves(self) -> bool:
        return self.action in {"source", "performance", "rewrite"}

    @property
    def source_type(self) -> str | None:
        if self.action == "source":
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
    source = ATTRIBUTION.search(text)
    attributed = bool(source and (not source[1] or source[1].strip() not in {"you", "i", "we"}))
    fields = tuple(dict.fromkeys(match.lastgroup for match in METRIC_TERMS.finditer(text)))
    comparison = bool(COMPARE_PATTERN.search(text))
    if (attributed or SOURCE_REQUEST.search(text)) and not (AVAILABILITY.search(text) and re.search(r"^(?:is|are|has|do we have)\b", text)):
        intent = "hook_analysis" if OPENING_LOCATION.search(text) or HOOK.search(text) and re.search(r"\b(?:quote|words|phrases?)\b", text) else "content_summary"
        return "source", intent, (), comparison, None
    if UNSUPPORTED.search(text) or (OUTCOME.search(text) and CAUSAL.search(text)):
        return "limit", "general", (), False, (
            "This analysis contains public metrics and source wording. It has no measurements for the requested outcome or causal effect."
        )
    if OUT_OF_SCOPE.search(text):
        return "limit", "general", (), False, "I can answer questions about this comparison's videos, public metrics, and available source evidence."
    if AVAILABILITY.search(text) and (fields or re.search(r"\b(?:data|metadata|transcripts?|captions?|descriptions?|sources?|evidence|fields?)\b", text)):
        return "availability", "metadata_missing", fields, False, None
    if REWRITE.search(text):
        return "rewrite", "rewrite_request", (), False, None
    if RECOMMEND.search(text):
        return "recommend", "improvement_suggestions", (), False, None
    if re.search(r"\b(?:real winner|overall winner|current .{0,35}decision|(?:who|which).{0,40}\b(?:wins?|leads?|performed better|performs better)|(?:which|who).{0,40}\bcreative (?:execution|quality))\b", text) and not fields:
        return "metric_comparison", "performance_reasoning", (), True, None
    if HOOK.search(text) and not fields:
        return "source", "hook_analysis", (), comparison, None
    analytical = re.search(r"^(?:why|explain why|what (?:might|could))\b|\b(?:perform(?:ed|s)?|outperform(?:ed|s)?)\b", text)
    if fields and analytical:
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
    return "source", "content_summary" if re.search(r"\b(?:summary|summari[sz]e|about|topic|story|message|transcript)\b", text) or comparison else "general", (), comparison, None


def resolve_request(
    message: str, *,
    bind_reference: Callable[[str, tuple[RequestedOperation, ...]], ReferenceBinding | None] | None = None,
) -> ResolvedRequest:
    unquoted = QUOTED.sub(lambda match: " " * len(match[0]), message)
    boundaries = list(CLAUSE.finditer(unquoted))
    if boundaries and re.fullmatch(r"(?:for|about|regarding|as for|in|on)\s+[^,;?!]+", unquoted[:boundaries[0].start()], re.I):
        boundaries.pop(0)
    starts = [0, *(match.end() for match in boundaries)]
    ends = [*(match.start() for match in boundaries), len(message)]
    parts = [message[start:end].strip(" ,;") for start, end in zip(starts, ends)]
    if not parts or len(parts) > 2:
        return ResolvedRequest((_limitation(message, "Please ask for one operation or one source operation with one canonical result."),))
    operations = []
    for part in parts:
        text = " ".join(part.casefold().replace("\u2019", "'").split())
        action, intent, fields, compare, limitation = _classify(text)
        bound = bind_reference(part, tuple(operations)) if bind_reference and not limitation else None
        if bound:
            if bound.limitation:
                return ResolvedRequest((_limitation(part, bound.limitation, bound.slots),))
            part = bound.text
            text = " ".join(part.casefold().replace("\u2019", "'").split())
            action, intent, fields, compare, limitation = _classify(text)
        scope_text = QUOTED.sub(" ", text)
        slots, reference, explicit = _scope(scope_text)
        if limitation:
            operations.append(_limitation(part, limitation, slots))
            continue
        attribution = ATTRIBUTION.search(scope_text)
        if action == "source" and attribution and attribution[1]:
            subject_slots, _, subject_explicit = _scope(attribution[1])
            if subject_explicit:
                slots, reference, explicit = subject_slots, None, True
        if bound:
            slots, reference, explicit = bound.slots, bound.reference, True
        if not explicit and operations and not compare and action != "limit":
            previous = operations[-1]
            if previous.explicit or previous.comparative and not REFERENCE_PENDING.search(scope_text):
                slots, explicit = previous.slots, previous.explicit
        if not explicit and not compare and REFERENCE_PENDING.search(scope_text):
            return ResolvedRequest((_limitation(part, REFERENCE_CLARIFICATION),))
        compare = len(slots) == 2 and (compare or explicit and action in {"source", "performance"})
        if action == "metric_comparison" and not compare:
            return ResolvedRequest((_limitation(part, "Please specify both videos for a comparison, or ask for the selected video's value.", slots),))
        operations.append(RequestedOperation(
            action, intent, part, slots, fields, reference, compare, explicit,
            subject=bound.subject if bound else operation_subject(part), contextual=bool(bound),
        ))
    if len(operations) == 2:
        a, b = operations
        if a.action == b.action == "metric" and a.slots == b.slots:
            return ResolvedRequest((replace(a, fields=tuple(dict.fromkeys(a.fields + b.fields)), contextual=a.contextual or b.contextual),))
        if a.retrieves == b.retrieves or any(op.action not in {"source", "performance", "metric", "metric_comparison", "recommend", "limit"} for op in operations):
            return ResolvedRequest((_limitation(message, "Please separate those operations into two questions so each can use the correct evidence and scope."),))
    return ResolvedRequest(tuple(operations))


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
