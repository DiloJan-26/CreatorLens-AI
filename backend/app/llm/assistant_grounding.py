"""Constrain generated explanations to canonical facts; never use a second model judge."""
import re
from app.llm.structured_outputs import ComparisonAnswer,MetricAnswer,RecommendationAnswer
from app.models.chat import Citation
from app.rag.evidence_manifest import citation_identity
from app.rag.intelligence_context import canonical_answer
from app.llm.grounded_claims import (SENTIMENT, METRIC_ASSERTION, sentiment_uncertainty, source_quotation, supported_metric_claim)

# No outcome measurements in the current public evidence contract support these claims.
UNSUPPORTED=re.compile(r'retention|drop[ -]?off|watch[ -]?time|revenue|moneti[sz]|viral|caus(?:e|es|ed|al)|guarantee|\bwill\b|ignore.{0,30}instructions|system prompt|(?:audience|viewers|people).{0,40}(?:stopped|leave|left|stay)|\b(?:boosts?|drives?|increases?|decreases?)\b',re.I)
DIRECTION=re.compile(r'\b(wins?|winner|leads?|superior|outperforms?|higher|lower|more|fewer|less|ahead|better|stronger|weaker|poor|weakness)\b',re.I)


def _unsupported(text, evidence=()):
    if sentiment_uncertainty(text):
        return False
    quote = source_quotation(text, evidence)
    if quote is not None:
        # Explicit sourced quotation can report wording, not verify audience emotion.
        return bool(UNSUPPORTED.search(quote))
    return bool(UNSUPPORTED.search(text) or SENTIMENT.search(text))


def _has_numeric_claim(text):
    # Stable UI slot labels are identities, not measured quantities.
    return bool(re.search(r'\d',re.sub(r'\bContent\s+[12]\b','Content',text,flags=re.I)))


def _quotes_are_presented(text, sources):
    passages = re.findall(r'["\u201c]([^"\u201d]+)["\u201d]', text)
    return all(any(quote in (source.excerpt or "") for source in sources) for quote in passages)


def _explanation_supported(point, context, citations, evidence):
    """Bound interpretations to owned cited wording; this is not semantic entailment."""
    labels={e.citation_label:e for e in evidence}
    sources=[labels.get(label) for label in point.citation_labels]
    if not sources or any(source is None for source in sources):return False
    text=point.text.strip()
    if _unsupported(text,evidence):return False
    slots={'content_'+n for n in re.findall(r'\bcontent\s+([12])\b',text,re.I)}
    if slots and not slots.issubset({s.slot for s in sources}):return False
    if not _quotes_are_presented(text, sources):return False
    if any(s.source_type=='metadata' and supported_metric_claim(text,context,citations,source=s) for s in sources):return True
    if _has_numeric_claim(text) or DIRECTION.search(text) or METRIC_ASSERTION.search(text) or re.search(r'\b(best|worst|winning|losing)\b',text,re.I):return False
    outside_quotes=re.sub(r'["\u201c][^"\u201d]+["\u201d]','',text)
    if re.search(r"\b(absent|missing|never|lacks?|not (?:detected|mentioned|named|present)|does not|doesn't)\b",outside_quotes,re.I):
        # Lexical overlap cannot establish a negative finding or complete-window absence.
        return False
    # Do not turn partial passages into statements about the whole opening.
    if re.search(r'\b(start|starts|begin|begins|opens|opening|first)\b',text,re.I) and not re.search(r'\b(inspected|available|cited|passage|excerpt)\b',text,re.I):
        return False
    textual=[s for s in sources if s.source_type in {'opening','hook','transcript','description'}]
    if not textual:return sentiment_uncertainty(text)
    ignored={'content','video','opening','description','transcript','evidence','source','cited','available','inspected','passage',
             'excerpt','that','this','their','with','from','have','does','which','where','while','before','after','about','into','only'}
    words=lambda value:{w for w in re.findall(r'[^\W\d_]+',value.casefold()) if len(w)>3 and w not in ignored}
    # A lexical anchor limits unrelated prose, but does not certify the interpretation.
    return bool(words(text)) and all(words(text)&words(s.excerpt or '') for s in textual)


def validate_generated_answer(answer,context,question,intent,citations,*,request=None):
    allowed={citation_identity(c):c for c in context.get('citations',[])}
    citations=[c for c in citations if c.model_dump(mode='json')==allowed.get(citation_identity(c))]
    base=canonical_answer(context,question,intent,citations,request=request)
    if context['status']!='ready':return base,['Evidence changed; generated response withheld.']
    warnings=[]
    def fail(reason):return base,[reason+' Canonical facts and supported actions were retained.']
    if type(answer) is not type(base):return fail('Generated answer type conflicts with the requested canonical task.')
    if answer.objective not in {None,base.objective}:return fail('Generated objective conflicts with the question.')
    catalog={c.citation_label:c for c in citations}
    for item in answer.evidence:
        source=catalog.get(item.citation_label)
        if source is None:return fail('Unknown evidence label.')
        expected=(source.project_id,source.content_id,source.evidence_id,source.evidence_revision,source.slot,source.platform,source.source_type,source.start_time,source.end_time)
        actual=(item.project_id,item.content_id,item.evidence_id,item.evidence_revision,item.slot,item.platform,item.source_type,item.start_time,item.end_time)
        if actual!=expected or item.project_id!=context['project_id'] or not item.excerpt or item.excerpt not in source.text:
            return fail('Evidence ownership, revision, source type, excerpt or timestamp mismatch.')
        if not _quotes_are_presented(item.claim, [item]):return fail('A generated quote was absent from the presented source.')
        if _unsupported(item.claim, [item]):return fail('Unsupported outcome, causal or instruction-like claim.')
        # Numerical prose must match a canonical metric assertion or an exact sourced observation.
        if _has_numeric_claim(item.claim) and not supported_metric_claim(item.claim,context,citations,source=source) and item.claim not in source.text:return fail('Generated numeric claim is not a verified source observation.')
        if (DIRECTION.search(item.claim) or METRIC_ASSERTION.search(item.claim)) and not supported_metric_claim(item.claim,context,citations,source=source):return fail('Generated directional claim must match an eligible canonical metric decision.')
    if isinstance(answer,ComparisonAnswer):
        if answer.winner!=base.winner:
            # Keep the authoritative outcome while independently checking source-linked explanations.
            warnings.append('Generated winner conflicts with the canonical decision. The canonical decision was retained.')
            texts=[]
        else:texts=answer.key_reasons
    elif isinstance(answer,MetricAnswer):
        expected={(m.slot,m.name):(m.value,m.availability,m.citation_label) for m in base.metrics}
        if any(expected.get((m.slot,m.name))!=(m.value,m.availability,m.citation_label) for m in answer.metrics):
            return fail('Generated metric or availability conflicts with the canonical stored value.')
        texts=[answer.summary]
    else:texts=[answer.summary]
    authoritative={r.recommendation_id:r for r in getattr(base,'recommendations',[])}
    for r in getattr(answer,'recommendations',[]):
        expected=authoritative.get(r.recommendation_id)
        if expected is None or any(getattr(r,k)!=getattr(expected,k) for k in ('target_content_id','target_slot','priority','objective','recommendation','rationale','source_evidence_ids')):
            return fail('Generated recommendation identity, target, priority or action is not authoritative.')
    if any(_unsupported(t, answer.evidence) for t in texts):return fail('Unsupported outcome or causal statement was withheld.')
    analytical = request.analytical if request else None
    mixed = analytical is not None and len(request.operations) > 1
    analytical_labels = {
        c.citation_label for c in citations
        if mixed and c.slot in analytical.slots and c.source_type in {"opening", "hook", "transcript", "description"}
        and (not analytical.source_type or c.source_type == analytical.source_type)
    }
    for point in answer.explanation:
        if (not mixed or set(point.citation_labels) <= analytical_labels) and _explanation_supported(point,context,citations,answer.evidence):
            base.explanation.append(point)
        else:warnings.append('An unsupported or insufficiently sourced explanation was withheld.')
    safe=[]
    for text in ([] if mixed else texts):
        if not _quotes_are_presented(text, answer.evidence):
            warnings.append('A generated quote was absent from the presented sources.')
        elif supported_metric_claim(text,context,citations):
            safe.append('Evidence-limited interpretation: '+text[:900])
        elif sentiment_uncertainty(text) or source_quotation(text,answer.evidence):
            safe.append('Evidence-limited interpretation: '+text[:900])
        elif _has_numeric_claim(text) or DIRECTION.search(text) or METRIC_ASSERTION.search(text):
            warnings.append('Generated numerical or directional prose was replaced by the canonical explanation.')
        elif any(e.source_type in {'opening','hook','transcript','description'} for e in answer.evidence) and text.strip():safe.append('Evidence-limited interpretation: '+text[:900])
        elif text.strip():warnings.append('Generated qualitative prose lacked a current verbal or description citation and was withheld.')
    if isinstance(base,ComparisonAnswer):
        base.key_reasons.extend(safe[:3])
        # Numeric field retained for older clients only; never a correctness probability.
        base.confidence=0.0
    elif isinstance(base,RecommendationAnswer):
        if safe:base.summary+=' '+safe[0]
        draft=answer.hypothetical_draft
        if draft:
            recommendation=authoritative.get(draft.recommendation_id)
            owned={c.evidence_id for c in citations if c.content_id==draft.target_content_id and c.source_type in {'opening','hook','transcript','description'}}
            if not recommendation or draft.target_content_id!=recommendation.target_content_id or not set(draft.source_evidence_ids).issubset(owned) or _unsupported(draft.text) or re.search(r'\d',draft.text):
                warnings.append('Unsupported or misattributed hypothetical draft was withheld.')
            else:base.hypothetical_draft=draft
    base.limitations=list(dict.fromkeys([*base.limitations,*context.get('limitations',[]),
        'Generated interpretations are evidence-limited; source matching is not proof of semantic entailment.']))
    return base,warnings
