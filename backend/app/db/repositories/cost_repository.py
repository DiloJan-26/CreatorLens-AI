from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, case, or_, cast, Numeric
from sqlalchemy.orm import Session

from app.db.models.llm_observability import CostEvent, LlmRun
from app.db.repositories._utils import utc_now
from app.llm.token_usage import TokenUsage
from app.llm.operation_telemetry import operation_scope, runtime_operation


class CostRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def record(
        self,
        *,
        llm_run_id: str,
        project_id: str | None,
        llm_provider: str,
        llm_model: str,
        usage: TokenUsage | None,
        estimated_cost_usd: Decimal | str | float | None,
        pricing_source: str | None = None, estimate_details: dict | None = None, event_key: str | None = None,
    ) -> CostEvent:
        values = dict(
            id=str(uuid4()), estimate_details=estimate_details, event_key=event_key,
            priced_subtotal_usd=_optional_cost((estimate_details or {}).get("priced_subtotal_usd")),cost_status=(estimate_details or {}).get("status"),
            llm_run_id=llm_run_id,
            project_id=project_id,
            llm_provider=_required_text(llm_provider, 32),
            llm_model=_required_text(llm_model, 128),
            input_tokens=_usage_count(usage, "input_tokens"),
            output_tokens=_usage_count(usage, "output_tokens"),
            total_tokens=_usage_count(usage, "total_tokens"),
            estimated_cost_usd=_optional_cost(estimated_cost_usd),
            pricing_source=_optional_text(pricing_source, 128),
            created_at=utc_now(),
        )
        if event_key:
            from app.core.access import insert_once

            insert_once(self.session, CostEvent, values, "event_key")
            return self.session.scalars(select(CostEvent).where(CostEvent.event_key == event_key)).one()
        event = CostEvent(**values)
        self.session.add(event)
        self.session.flush()
        return event

    def list_for_run(self, llm_run_id: str) -> list[dict[str, Any]]:
        events = self.session.scalars(
            select(CostEvent)
            .where(CostEvent.llm_run_id == llm_run_id)
            .order_by(CostEvent.created_at)
        ).all()
        return [self.to_record(event) for event in events]

    def list_for_project(
        self,
        project_id: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        events = self.session.scalars(
            select(CostEvent)
            .where(CostEvent.project_id == project_id)
            .order_by(CostEvent.created_at.desc())
            .limit(max(1, min(limit, 500)))
        ).all()
        return [self.to_record(event) for event in events]

    def summary(self, *, project_id=None, owner_id=None, operation_type=None) -> dict[str, Any]:
        scope = operation_scope(project_id, owner_id, operation_type) & runtime_operation()
        runs = select(
            func.count(LlmRun.id), func.sum(LlmRun.provider_invocation_count),
            _count((LlmRun.llm_provider == 'internal') & (LlmRun.llm_model == 'deterministic_metric_answer')),
            _count(LlmRun.provider_invocation_count.is_(None)),
        ).where(scope)
        operations, invocations, deterministic, legacy = self.session.execute(runs).one()
        costs = self.session.execute(_cost_aggregate(scope)).one()
        return {
            **_cost_summary(costs), 'total_operations': operations, 'model_invocations': invocations or 0,
            'deterministic_operations': deterministic or 0, 'legacy_invocation_unknown': legacy or 0,
        }

    def daily(self, scope):
        # Roll up on the run day even when the cost row arrived later or is missing.
        created = LlmRun.created_at
        if self.session.get_bind().dialect.name == 'postgresql':
            created = func.timezone('UTC', created)
        day = func.date(created).label('day')
        rows = self.session.execute(_cost_aggregate(scope & runtime_operation()).add_columns(day).group_by(day))
        for row in rows:
            costs = _cost_summary(row)
            subtotal = costs['priced_subtotal_usd']
            costs['priced_subtotal_usd'] = str(subtotal) if subtotal is not None else None
            costs.pop('estimated_cost_usd')  # Daily activity exposes only the subtotal and coverage.
            yield str(row.day), costs

    @staticmethod
    def to_record(event: CostEvent) -> dict[str, Any]:
        result={column.name:getattr(event,column.name) for column in event.__table__.columns}
        details=event.estimate_details or {}
        for name in ('estimated_cost_usd','priced_subtotal_usd'):
            if details.get(name) is not None:result[name]=Decimal(details[name])
        return result


def _optional_cost(value: Decimal | str | float | None) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        cost = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not cost.is_finite() or cost < 0:
        return None
    try:
        return cost.quantize(Decimal("0.00000001"))
    except InvalidOperation:
        return None


def _usage_count(usage: TokenUsage | None, field: str) -> int | None:
    if usage is None:
        return None
    value = getattr(usage, field)
    return max(value, 0) if value is not None else None


def _required_text(value: str, limit: int) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("Required cost metadata cannot be empty.")
    return normalized[:limit]


def _optional_text(value: str | None, limit: int) -> str | None:
    normalized = (value or "").strip()
    return normalized[:limit] if normalized else None


def exact_cost_expression(*,subtotal=False):
    """New estimates retain sub-cent precision in existing JSON; legacy columns stay untouched."""
    name='priced_subtotal_usd' if subtotal else 'estimated_cost_usd'
    stored=cast(CostEvent.estimate_details[name].as_string(),Numeric(24,12))
    legacy=func.coalesce(CostEvent.priced_subtotal_usd,CostEvent.estimated_cost_usd) if subtotal else CostEvent.estimated_cost_usd
    return func.coalesce(stored,legacy)


def _count(predicate):
    return func.sum(case((predicate, 1), else_=0))


def _cost_aggregate(scope):
    inference = or_(LlmRun.provider_invocation_count > 0,
                    LlmRun.provider_invocation_count.is_(None) & (LlmRun.llm_provider != 'internal'))
    priced = inference & CostEvent.estimated_cost_usd.is_not(None)
    deterministic = (LlmRun.llm_provider == 'internal') & (
        LlmRun.llm_model == 'deterministic_metric_answer'
    ) & (LlmRun.provider_invocation_count == 0)

    def tokens(event_count, run_count):
        # Use run usage when the cost write is missing. A present cost row supplies
        # its own counts, so historical multi-event runs never add run usage twice.
        return func.sum(case((CostEvent.id.is_(None), run_count), else_=event_count))

    return select(
        func.count(CostEvent.id).label('event_count'),
        tokens(CostEvent.input_tokens, LlmRun.input_tokens).label('input_tokens'),
        tokens(CostEvent.output_tokens, LlmRun.output_tokens).label('output_tokens'),
        tokens(CostEvent.total_tokens, LlmRun.total_tokens).label('total_tokens'),
        func.sum(case((deterministic & CostEvent.id.is_(None), cast(0, Numeric(24, 12))),
                      else_=exact_cost_expression())).label('estimate'),
        func.sum(case((inference, exact_cost_expression(subtotal=True)))).label('inference_subtotal'),
        _count(inference).label('inference_events'),
        _count(priced).label('priced'),
        _count(priced & CostEvent.cost_status.is_(None)).label('legacy_prices'),
        _count(deterministic | ((LlmRun.llm_provider == 'internal') & (CostEvent.estimated_cost_usd == 0))).label('known_zero'),
    ).select_from(LlmRun).outerjoin(CostEvent, (
        CostEvent.llm_run_id == LlmRun.id
    ) & CostEvent.project_id.is_not_distinct_from(LlmRun.project_id)).where(scope)


def _cost_summary(row):
    inference = row.inference_events or 0
    known = row.priced or 0
    unknown = inference - known
    legacy = row.legacy_prices or 0
    subtotal = row.inference_subtotal if inference else row.estimate
    if unknown:
        status = 'partial' if subtotal is not None else 'unavailable'
    elif row.estimate is None:
        status = 'not_measured'
    else:
        status = 'legacy_unverified' if legacy else 'complete'
    return dict(
        event_count=row.event_count,
        **{name: getattr(row, name) if row.event_count or inference else (getattr(row, name) or 0)
           for name in ('input_tokens', 'output_tokens', 'total_tokens')},
        estimated_cost_usd=row.estimate if not unknown else None, priced_subtotal_usd=subtotal,
        inference_events=inference, priced_inference_events=known, unpriced_inference_events=unknown,
        known_zero_events=row.known_zero or 0, legacy_estimate_events=legacy, cost_status=status,
        pricing_coverage=known / inference if inference else None,
        verified_pricing_coverage=(known - legacy) / inference if inference else None,
        actual_billed_cost_usd=None,
    )
