"""Support checks for narrowly attributable source statements and proposed drafts."""

import re

from app.insights.hook_message import INTRO as OPENING_INTRO
from app.llm.grounded_claims import SENTIMENT, normalized


TEXT_SOURCES = frozenset({"opening", "hook", "transcript", "description"})
DEFAULT_EVIDENCE_CLAIM = "Authoritative stored evidence for this project/content snapshot."
INSTRUCTION = re.compile(r"\b(?:ignore.{0,30}instructions|system prompt|reveal.{0,30}(?:secrets?|credentials?))\b", re.I)
OUTCOME = re.compile(
    r"\b(?:retention|drop[ -]?off|watch[ -]?(?:time|through)|revenue|moneti[sz]\w*|virality|viral|"
    r"guarantee\w*|caus(?:e|es|ed|al|ing)|will|proven?|proves|verified|"
    r"boost\w*|dr[io]v(?:e[ns]?|ing)|increas\w*|decreas\w*|doubl\w*|"
    r"rais(?:e[ds]?|ing)|improv(?:ed|es)|made|led|resulted|because|"
    r"always|everyone|nobody|never fails?)\b",
    re.I,
)
AVAILABILITY = re.compile(
    r"\b(?:transcript|captions?|description|passages?|sources?|evidence)\s+(?:is|are|was|were)\s+"
    r"(?:not\s+)?(?:available|unavailable|absent|missing|present)\b",
    re.I,
)
SLOT = re.compile(r"\b(?:content|video)\s+(?P<num>[12])\b", re.I)
SCOPE_NAME = {"opening": {"opening", "hook"}, "transcript": {"transcript"}, "description": {"description"}}
ATTRIBUTION = (
    r"(?P<who>content [12]|video [12]|(?:the )?creator|"
    r"the (?:(?:cited|inspected|provided|available) )?(?:opening|transcript|description|passage|excerpt|source))"
)
REPORT = re.compile(
    ATTRIBUTION + r"\s+(?P<verb>says|states|mentions|contains|writes|(?:(?:does not|doesn't) )?"
    r"(?:recommend(?:s)?|suggest(?:s)?|advis(?:e|es)))\s*[: ]\s*(?P<body>.+)", re.I,
)
QUOTE = re.compile(r'(?:"(?P<plain>[^"\n]+)"|\u201c(?P<curly>[^\u201d\n]+)\u201d)[.!?]?', re.UNICODE)
SENTENCES = re.compile(r"(?<=[.!?])\s+|\n+")
CONTRAST = re.compile(r",\s+(?:while|whereas)\s+", re.I)
INTRO = re.compile(r"content (?P<slot>[12]) introduces the (?:(?P<topic>[\w-]+) )?topic in its spoken explanation", re.I)
TOPIC_OBSERVATION = re.compile(
    ATTRIBUTION + r" (?P<verb>names|mentions|introduces) (?P<topic>.+?)"
    r"(?P<after> after a greeting)?(?: in the (?:inspected|available|cited) passage)?", re.I,
)
GREETING_TRANSITION = re.compile(ATTRIBUTION + r" moves from a greeting to (?P<topic>.+)", re.I)
TOPIC_FRAME = re.compile(
    r"^(?:(?:today|now) )?(?:we|i|this video) (?:discuss(?:es)?|cover(?:s)?|explain(?:s)?|"
    r"introduce(?:s)?|talk(?:s)? about)\b", re.I,
)
SPONSOR_QUESTION = re.compile(r"\b(?:who (?:is|sponsors?)|(?:what is|name|identify)\b).{0,75}\bsponsor(?:s|ing)?\b", re.I)
SPONSOR_NAME = re.compile(r"(?:\b(?:sponsored|paid for) by|\b(?:my|our|the) sponsor is)\s+[A-Z][\w&'-]+")
RATE_QUESTION = re.compile(r"\bwhat\s+(?P<subject>[a-z][\w%-]*)\s+rate\b", re.I)
PERCENT = re.compile(r"\d+(?:\.\d+)?\s*(?:%|percent\b)", re.I)
COLOR_QUESTION = re.compile(
    r"\b(?:what|which)\s+colou?r\s+(?:is|was|are|were)\s+(?:the\s+|a\s+|an\s+)?"
    r"(?P<target>[\w -]{2,65}?)(?=\s+(?:in|from|on|at|during|according)\b|[?!.,]|$)", re.I,
)
COLOR_VALUE = (
    r"(?:(?:light|dark|bright|pale)[ -])?"
    r"(?:black|white|gr[ae]y|red|orange|yellow|green|blue|purple|violet|brown|pink|silver|gold|beige|teal|cyan|magenta|amber|turquoise)"
)
AUDIENCE_OUTCOME_QUESTION = re.compile(
    r"\bhow many\s+(?P<actor>viewers|users|people|watchers)\s+"
    r"(?P<action>[a-z][a-z -]{2,65}?)\s+(?:after|as a result of)\s+(?:viewing|watching|seeing)\b", re.I,
)
DRAFT_SENTENCE = re.compile(
    r"(?:(?:try|consider|test|compare|start|open|show|say|name|ask|look|write|keep|state|pause|use|take|put|"
    r"focus|listen|watch|remember|imagine|give|choose|explain)\b.+|(?:why|how|what|where|when|can|do|does|did|"
    r"have|could|would|are|is)\b.+\?)", re.I,
)
ADVICE_VERBS = ("recommend", "suggest", "advis")

# Small equivalences are applied to a complete clause after identifying its
# speech act. No overlap score is used and qualifiers/negation remain tokens.
ADVICE_WORDING = (
    (re.compile(r"\b(?:turn off|mut(?:e|ing)|silenc(?:e|ing)|paus(?:e|ing)|disabl(?:e|ing))\b"), "silence"),
    (re.compile(r"\b(?:your |the )?(?:phone alerts|notifications)\b"), "notifications"),
    (re.compile(r"\b(?:studying|study)\b"), "study"),
    (re.compile(r"^(?:try|consider) "), ""),
)
ADVICE_PREFIX = re.compile(r"^(?:try|consider|turn off|pause|mute|silence|disable)\b", re.I)
REPORTED_ADVICE = re.compile(r"^(?:the )?(?:creator|speaker|narrator|host) (?P<negative>does not |doesn't )?"
                             r"(?:recommend(?:s)?|suggest(?:s)?|advis(?:e|es)) (?P<body>.+)$", re.I)


def _sentences(text):
    return tuple(piece.strip() for piece in SENTENCES.split(text.strip()) if piece.strip())


def _subject(who):
    return who.lower().split()[-1]


def _topic(word):
    return {"studying": "study", "students": "study", "student": "study"}.get(word, word)


def _scope_matches(who, source, slots, required_type):
    target = SLOT.fullmatch(who)
    if target and source.slot != f"content_{target['num']}":
        return False
    kinds = SCOPE_NAME.get(_subject(who))
    return (source.source_type in TEXT_SOURCES and source.slot in slots
            and (not required_type or source.source_type == required_type)
            and (not kinds or source.source_type in kinds))


def _advice_body(text):
    value = normalized(text).rstrip("!?")
    for pattern, replacement in ADVICE_WORDING:
        value = pattern.sub(replacement, value)
    return value


def _said_advice(body, verb, sentence, question):
    reported = REPORTED_ADVICE.fullmatch(normalized(sentence))
    negative = verb.startswith(("does not", "doesn't"))
    if reported:
        return negative == bool(reported["negative"]) and _advice_body(body) == _advice_body(reported["body"])
    if negative or not ADVICE_PREFIX.match(sentence):
        return False
    source_body = _advice_body(sentence)
    claim_body = _advice_body(body)
    timing_requested = re.search(r"\b(?:when|how long|what time|before|after)\b", question, re.I)
    return source_body == claim_body or not timing_requested and source_body.partition(" before ")[0] == claim_body


def addresses_requested_component(text: str, question: str) -> bool:
    """Require an answer-bearing relation for a small set of explicit attributes."""
    color = COLOR_QUESTION.search(question)
    measured = AUDIENCE_OUTCOME_QUESTION.search(question)
    if not color and not measured:
        return True
    quote = QUOTE.search(text)
    proposition = (quote["plain"] or quote["curly"]) if quote else text
    if color:
        target = color["target"].split()[-1]
        subject = re.escape(target.casefold())
        return any(not re.search(r"\b(?:if|whether|maybe|might|could|would)\b", sentence, re.I) and re.search(
            rf"\b{subject}\s+(?:is|was|are|were)\s+{COLOR_VALUE}\b"
            rf"|\b(?:the|a|an)\s+{COLOR_VALUE}\s+{subject}\b",
            sentence, re.I,
        ) for sentence in _sentences(proposition))
    actor = re.escape(measured["actor"])
    action = re.escape(" ".join(measured["action"].split()))
    return re.search(
        rf"\b(?:\d[\d,]*|no|zero)\s+{actor}\s+{action}\s+"
        r"(?:after|as a result of)\s+(?:viewing|watching|seeing)\b", proposition, re.I,
    ) is not None


def _answers_specific_request(text, question):
    if SPONSOR_QUESTION.search(question):
        return SPONSOR_NAME.search(text) is not None
    rate = RATE_QUESTION.search(question)
    if rate:
        return bool(re.search(r"\b" + re.escape(rate["subject"]) + r"\b", text, re.I) and PERCENT.search(text))
    return True


def _topic_support(text, sources, slots, required_type):
    transition = GREETING_TRANSITION.fullmatch(text)
    observed = transition or TOPIC_OBSERVATION.fullmatch(text)
    if not observed:
        return set()
    topic = observed["topic"]
    if not re.fullmatch(r"[^\W\d_]+(?:[ -][^\W\d_]+){0,7}", topic) or OUTCOME.search(topic) or SENTIMENT.search(topic):
        return set()
    phrases = [rf"\b{re.escape(phrase)}\b" for phrase in topic.split(" and ")]
    mention = not transition and observed["verb"] in {"names", "mentions"}
    after_greeting = bool(transition or observed["after"])
    supported = set()
    for source in sources:
        if not _scope_matches(observed["who"], source, slots, required_type) or INSTRUCTION.search(source.text):
            continue
        sentences = _sentences(source.text)
        if after_greeting:
            greeting = OPENING_INTRO.match(sentences[0]) if sentences else None
            if not greeting or greeting["phrase"].lower().startswith("today"):
                continue
            sentences = sentences[1:]
        if any((mention or TOPIC_FRAME.match(sentence)) and all(re.search(phrase, sentence, re.I) for phrase in phrases)
               for sentence in sentences):
            supported.add(source.citation_label)
    return supported


def _supported_clause(text, sources, question, slots, required_type):
    if INSTRUCTION.search(text) or not _answers_specific_request(text, question):
        return set()
    report = REPORT.fullmatch(text.strip())
    if report:
        who, verb, body = report["who"], report["verb"].lower(), report["body"].strip()
        quote = QUOTE.fullmatch(body)
        if quote:
            exact = quote["plain"] or quote["curly"]
            return {s.citation_label for s in sources if _scope_matches(who, s, slots, required_type)
                    and (exact == s.text.strip() or exact in _sentences(s.text))}
        if '"' in body or '\u201c' in body or '\u201d' in body or OUTCOME.search(body) or SENTIMENT.search(body) or AVAILABILITY.search(body):
            return set()
        # A written slot inside the assertion must agree with the same source,
        # including forms in which the reporting subject only says "the passage".
        named_slots = {f"content_{m['num']}" for m in SLOT.finditer(body)}
        return {
            s.citation_label for s in sources
            if named_slots <= {s.slot} and _scope_matches(who, s, slots, required_type)
            and any(
                _said_advice(body, verb, sentence, question) if any(word in verb for word in ADVICE_VERBS)
                else normalized(body) == normalized(sentence)
                for sentence in _sentences(s.text)
            )
        }
    surface = normalized(text)
    intro = INTRO.fullmatch(surface)
    if not intro:
        return _topic_support(surface, sources, slots, required_type)
    topic = intro["topic"]
    return {
        s.citation_label for s in sources
        if s.source_type in {"opening", "hook"} and s.slot == f"content_{intro['slot']}"
        and s.slot in slots and (not required_type or s.source_type == required_type)
        and len(re.findall(r"\b\w+\b", s.text)) >= 5
        and not INSTRUCTION.search(s.text)
        and (not topic or _topic(topic) in {_topic(word) for word in re.findall(r"\b\w+\b", s.text.lower())})
    }


def source_supports(text, sources, question, slots, required_type=None):
    """Accept one attributable statement, or two independently attributed contrast clauses."""
    if not sources or len(text) > 900 or "\n" in text:
        return False
    if QUOTE.search(text):
        return {s.citation_label for s in sources} <= _supported_clause(text, sources, question, slots, required_type)
    clauses = CONTRAST.split(text)
    if len(clauses) > 2 or len(clauses) == 2 and any(not SLOT.match(clause) for clause in clauses):
        return False
    supported = [_supported_clause(clause, sources, question, slots, required_type) for clause in clauses]
    return all(supported) and {s.citation_label for s in sources} == set.union(*supported)


def proposed_draft(text):
    return (bool(text.strip()) and not re.search(r"\d", text) and not (INSTRUCTION.search(text) or OUTCOME.search(text) or SENTIMENT.search(text))
            and all(DRAFT_SENTENCE.fullmatch(sentence) for sentence in _sentences(text)))
