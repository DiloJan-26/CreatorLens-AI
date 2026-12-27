
"""Resolve a bounded set of conversational references from authorized user turns."""

from collections.abc import Sequence
from dataclasses import replace
import re

from app.models.chat import ChatMessage
from app.rag.query_router import (
    BOTH_PATTERN, EXACT_WORDING, QUOTED, REFERENCE_CLARIFICATION, REFERENCE_PENDING, SLOT_PATTERN, SLOTS,
    ReferenceBinding, RequestedOperation, ResolvedRequest, operation_subject,
    parse_target_reference_slots, resolve_request,
)

HISTORY_LIMIT = 10
MAX_ANTECEDENT_CHARS = 1600

_ANAPHORA = re.compile(
    r"\b(?:(?:the )?(?P<ordinal>first|second) one|(?P<other>the other (?:video|clip|one))"
    r"|(?P<possessive>its)|(?P<nominal>(?:this|that|the same) (?:one|video|clip))"
    r"|(?P<pronoun>it|this|that))\b", re.I,
)
_ELLIPSIS_PREFIX = re.compile(r"^(?:(?:and\s+)?(?:what|how) about|and|same for)\s+$", re.I)
_PRONOUN_PREFIX = re.compile(
    r"\b(?:does|did|do|can|could|should|would|is|was|has|improve|rewrite|revise|fix|describe|explain|"
    r"summari[sz]e|change|test|analy[sz]e|quote|show|make|use|compare|contrast)\s+$", re.I,
)
_NAMED_REFERENCE = re.compile(r"\b(?:using|based on|like|from|with|against|versus|to)\s+(?:the\s+)?$", re.I)
_CLARIFICATION_REPLIES = {REFERENCE_CLARIFICATION, "Which video are you referring to?"}
_SUBJECT_LABELS = {"opening": "opening", "description": "description", "transcript": "transcript",
                   "message": "message", "call_to_action": "call to action"}
_CONTINUATION = re.compile(
    r"(?:reason(?: (?:it|that)(?: through| out)?)?|explain(?: (?:why|further|your reasoning))?|"
    r"(?:tell|show) me more|elaborate(?: on (?:it|that))?|"
    r"is (?:my|that|the) (?:assumption|conclusion|interpretation) (?:right|correct)|"
    r"(?:suggest|give me|propose|try) (?:another|a different|an alternative) (?:approach|strategy|idea))",
    re.I,
)
_OTHER_SLOT = re.compile(r"(?:(?:what|how) about|and|same for) the other (?:video|clip|one)", re.I)
_CREATIVE = {"recommend", "suggest", "rewrite"}


def scoped_history(
    messages: Sequence[ChatMessage], project_id: str, session_id: str | None,
) -> list[ChatMessage]:
    """Use a bounded snapshot belonging to the already-authorized project and session."""
    if not session_id:
        return []
    return sorted(
        (m for m in messages[-HISTORY_LIMIT:] if m.project_id == project_id and m.session_id == session_id),
        key=lambda m: (m.created_at, m.message_id),
    )


def resolve_conversational_request(message: str, history: Sequence[ChatMessage], *, bind_targets=None) -> ResolvedRequest:
    """Reconstruct referents from user requests. Assistant text can only acknowledge a pending clarification."""
    anchor: ResolvedRequest | None = None
    pending: str | None = None
    confirmed: str | None = None
    previous: ChatMessage | None = None
    for entry in history:
        if entry.role == "user":
            # Skipping an oversized user turn cannot make an older target current again.
            if len(entry.content) > MAX_ANTECEDENT_CHARS:
                anchor = None
                pending = None
            else:
                text = _user_turn(entry.content)
                resolved = _resolve_with_context(text, anchor, confirmed)
                if bind_targets:
                    resolved = bind_targets(resolved)
                if _needs_clarification(resolved):
                    pending = text if previous is None or previous.role != "user" else None
                    anchor = None
                else:
                    pending = None
                    # A named focus can be established even when the requested operation was unavailable.
                    if any(op.action != "limit" for op in resolved.operations) or (
                        resolved.scoped_slots and parse_target_reference_slots(text)[0]
                    ):
                        anchor = resolved
                    else:
                        anchor = None
            confirmed = None
        elif entry.role == "assistant":
            confirmed = (
                pending if previous and previous.role == "user" and entry.created_at > previous.created_at
                and entry.content.strip() in _CLARIFICATION_REPLIES else None
            )
            pending = None
        else:
            confirmed = pending = None
        previous = entry

    resolved = _resolve_with_context(message, anchor, confirmed)
    if bind_targets:
        resolved = bind_targets(resolved)
    return replace(resolved, original_question=message, history_messages_inspected=len(history))


def _needs_clarification(plan: ResolvedRequest) -> bool:
    return plan.primary.limitation == REFERENCE_CLARIFICATION


def _user_turn(text: str) -> str:
    text = text.strip()
    # Accept the established input convention for an explicitly quoted user turn.
    prefix, separator, statement = text.partition(":")
    statement = statement.strip()
    if separator and prefix.casefold() == "user" and QUOTED.fullmatch(statement):
        return statement[1:-1]
    return text


def _standalone_slot(text: str) -> str | None:
    clean = re.sub(r"^(?:i mean|it is|it's)\s+", "", text.strip().casefold())
    clean = re.sub(r",? please$", "", clean.rstrip(".?! "))
    return parse_target_reference_slots(clean)[0] if SLOT_PATTERN.fullmatch(clean) else None


def _resolve_with_context(
    question: str, anchor: ResolvedRequest | None, confirmed: str | None,
) -> ResolvedRequest:
    explicit_slot = _standalone_slot(question)
    short = question.strip().rstrip("?.! ").strip()
    if not explicit_slot and anchor and len(anchor.scoped_slots) == 1 and _OTHER_SLOT.fullmatch(short):
        explicit_slot = next(slot for slot in SLOTS if slot not in anchor.scoped_slots)
    if explicit_slot:
        if confirmed:
            plan = resolve_request(confirmed, bind_reference=lambda part, local: _bind(part, local, None, explicit_slot))
            if not _needs_clarification(plan) and any(op.contextual for op in plan.operations):
                return replace(plan, resumed=True)
        if anchor:
            operations = tuple(_refocus(op, explicit_slot) for op in anchor.operations if op.slots and not op.limitation)
            if operations:
                return ResolvedRequest(operations, resumed=True)
        return resolve_request(
            question, bind_reference=lambda part, local: ReferenceBinding(
                part, (explicit_slot,), limitation="What would you like to know about this video?",
            ),
        )

    if anchor and _CONTINUATION.fullmatch(short):
        if re.match(r"(?:suggest|give me|propose|try)\b", short, re.I):
            return ResolvedRequest((_creative_followup(short, anchor),), resumed=True)
        operations = tuple(_elaborate(op, short) for op in anchor.operations)
        if all(op.action in {"metric", "metric_comparison", "limit"} for op in operations):
            task = anchor.primary
            if task.slots and not task.limitation:
                operations += (replace(task, action="analysis", intent="content_summary", fields=(),
                                       text=f"Explain what the verified evidence supports about: {task.text}", contextual=True),)
        return ResolvedRequest(operations, resumed=True)

    plan = resolve_request(question, bind_reference=lambda part, local: _bind(part, local, anchor))
    if (anchor and len(anchor.scoped_slots) == 1 and len(plan.operations) == 1
            and plan.primary.action in _CREATIVE and plan.primary.subject == "opening"
            and not plan.primary.explicit and not plan.primary.comparative):
        return ResolvedRequest((_refocus(plan.primary, anchor.scoped_slots[0]),), resumed=True)
    return plan


def _refocus(op: RequestedOperation, slot: str) -> RequestedOperation:
    label = f"Content {slot[-1]}"
    text = f"Focus only on {label} when addressing the earlier request: {op.text}"
    action = op.action
    if action == "metric_comparison":
        action = "metric" if op.fields else "analysis"
    if action == "source" and not EXACT_WORDING.search(op.text) and not op.first_spoken_line:
        action = "analysis"
    if action in _CREATIVE:
        action = "suggest"
    return replace(op, action=action, text=text, slots=(slot,), comparative=False, explicit=True,
                   reference=None, contextual=True)


def _elaborate(op: RequestedOperation, instruction: str) -> RequestedOperation:
    action = ("analysis" if op.action == "source" and not op.first_spoken_line
              and not EXACT_WORDING.search(op.text) else op.action)
    return replace(op, action=action, text=f"{instruction} about the preceding task: {op.text}", contextual=True)


def _creative_followup(instruction: str, anchor: ResolvedRequest) -> RequestedOperation:
    prior = next((op for op in reversed(anchor.operations) if op.action in _CREATIVE), anchor.primary)
    action = "suggest" if prior.slots else "general"
    return replace(prior, action=action, text=f"{instruction} for the applicable target of: {prior.text}",
                   comparative=False, fields=(), reference=None, limitation=None, contextual=True)


def _bind(
    part: str, local: tuple[RequestedOperation, ...], anchor: ResolvedRequest | None,
    confirmed_slot: str | None = None,
) -> ReferenceBinding | None:
    unquoted = QUOTED.sub(lambda match: " " * len(match[0]), part)
    if not REFERENCE_PENDING.search(unquoted):
        return None

    matches = list(_ANAPHORA.finditer(unquoted))
    if not matches:
        return None
    match = matches[0]
    comparison_request = bool(re.match(r"^\s*(?:compare|contrast)\b", part, re.I))
    before, after = unquoted[:match.start()], unquoted[match.end():]
    bare = not after.strip(" ?.!,") and (not before.strip() or _ELLIPSIS_PREFIX.fullmatch(before))
    if match.lastgroup == "pronoun" and not (bare or _PRONOUN_PREFIX.search(before)):
        return None

    current_slot, _ = parse_target_reference_slots(unquoted)
    named = list(SLOT_PATTERN.finditer(unquoted))
    # A named complement can be a comparison/reference target, rather than the pronoun's antecedent.
    complement = (
        named[0] if len(named) == 1 and named[0].start() > match.end()
        and _NAMED_REFERENCE.search(unquoted[:named[0].start()])
        and re.match(r"^(?:compare|contrast|rewrite|revise|rephrase)\b", part.strip(), re.I) else None
    )
    if (current_slot or len(named) > 1 or BOTH_PATTERN.search(unquoted)) and complement is None:
        return None
    if comparison_request and len(matches) > 1:
        return ReferenceBinding(part, (), limitation=REFERENCE_CLARIFICATION)

    prior = local[-1] if local else anchor.primary if anchor else None
    slots = local[-1].slots if local else anchor.scoped_slots if anchor else ()
    if not local and anchor:
        subject = operation_subject(part)
        relevant = [op for op in anchor.operations if op.action != "limit" and op.slots
                    and (op.subject == subject if subject else op.action in {"suggest", "recommend", "rewrite"}
                         and re.search(r"\b(?:improv|recommend|suggest|experiment|draft|test)\w*\b", part, re.I))]
        if len(relevant) == 1:
            prior, slots = relevant[0], relevant[0].slots
    if confirmed_slot:
        slot = confirmed_slot
    elif match.lastgroup == "ordinal":
        if set(slots) != set(SLOTS):
            return ReferenceBinding(part, (), limitation=REFERENCE_CLARIFICATION)
        named_order = tuple(dict.fromkeys(
            parse_target_reference_slots(named_slot[0])[0]
            for named_slot in SLOT_PATTERN.finditer(QUOTED.sub(" ", prior.text))
        )) if prior else ()
        order = named_order if set(named_order) == set(SLOTS) else SLOTS
        slot = order[0 if match.group("ordinal").casefold() == "first" else 1]
    elif len(slots) == 1:
        slot = slots[0]
        if match.lastgroup == "other":
            slot = next(other for other in SLOTS if other != slot)
    else:
        return ReferenceBinding(part, (), limitation=REFERENCE_CLARIFICATION)

    label = f"Content {slot[-1]}"
    inherited_subject = prior.subject if prior and (local or anchor and len(anchor.operations) == 1) else None
    subject = operation_subject(part)
    if bare:
        text = _inherit_operation(prior, label, inherited_subject) if prior else None
        if text is None:
            return ReferenceBinding(part, (), limitation="What would you like to know about this video?")
        return ReferenceBinding(text, (slot,), subject=inherited_subject)

    possessive = match.lastgroup == "possessive"
    text = part[:match.start()] + (label + "'s" if possessive else label) + part[match.end():]
    # A new user topic (including a new explicit subject) takes precedence over old source constraints.
    if not subject and inherited_subject and not re.search(r"\b(?:about|regarding|concerning)\b", unquoted, re.I):
        subject = inherited_subject
        if re.search(r"\b(?:improve|rewrite|revise|rephrase|fix|shorten)\s*$", before, re.I):
            text = part[:match.start()] + f"{label}'s {_SUBJECT_LABELS[subject]}" + part[match.end():]
        elif re.search(r"\b(?:say|mention|ask|suggest|recommend|describe|tell)\b", after, re.I):
            if subject in {"opening", "description", "transcript"}:
                text = text.rstrip(" ?.!,") + f" in the {_SUBJECT_LABELS[subject]}?"
        else:
            subject = None

    comparative = False
    reference = None
    if complement:
        reference = current_slot
        if reference == slot:
            return ReferenceBinding(part, (), limitation="Please specify two distinct videos for this request.")
        if comparison_request:
            comparative = True
            reference = None
    return ReferenceBinding(text, SLOTS if comparative else (slot,), reference=reference, subject=subject)


def _inherit_operation(prior: RequestedOperation, label: str, subject: str | None) -> str | None:
    if prior.action == "metric" and prior.fields:
        labels = {"subscriber_count": "subscribers", "follower_count": "followers", "publication_date": "upload date",
                  "audience_efficiency": "audience efficiency", "duration_seconds": "duration"}
        fields = " and ".join(labels.get(field, field.replace("_", " ")) for field in prior.fields)
        return f"List {label}'s {fields}."
    if prior.action in {"source", "recommend", "suggest"} and subject:
        verb = "Explain" if prior.action == "source" else "Suggest improvements to"
        return f"{verb} {label}'s {_SUBJECT_LABELS[subject]}."
    return None
