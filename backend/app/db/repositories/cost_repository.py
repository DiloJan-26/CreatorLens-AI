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
        aggregate, _ = _cost_aggregate(scope)
        costs = self.session.execute(aggregate).one()
        return {
            **_cost_summary(costs), 'total_operations': operations, 'model_invocations': invocations or 0,
            'deterministic_operations': deterministic or 0, 'legacy_invocation_unknown': legacy or 0,
        }

    def daily(self, scope):
        # Roll up on the run day even when the cost row arrived later or is missing.
        aggregate, created = _cost_aggregate(scope & runtime_operation())
        if self.session.get_bind().dialect.name == 'postgresql':
            created = func.timezone('UTC', created)
        day = func.date(created).label('day')
        rows = self.session.execute(aggregate.add_columns(day).group_by(day))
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
    estimate = exact_cost_expression()
    subtotal = exact_cost_expression(subtotal=True)
    # Runtime writes one idempotent cost event per inference. Prefer it over
    # unkeyed records; preserve older event-only history when call count is unknown.
    rows = select(
        LlmRun.created_at, LlmRun.provider_invocation_count.label("calls"),
        LlmRun.llm_provider.label("provider"), LlmRun.llm_model.label("model"),
        LlmRun.input_tokens.label("run_input"), LlmRun.output_tokens.label("run_output"),
        LlmRun.total_tokens.label("run_total"),
        CostEvent.id.label("event_id"), CostEvent.cost_status,
        CostEvent.input_tokens, CostEvent.output_tokens, CostEvent.total_tokens,
        estimate.label("estimate"), subtotal.label("subtotal"),
        func.row_number().over(partition_by=LlmRun.id, order_by=(
            case((CostEvent.event_key == LlmRun.id + ":inference", 0),
                 (estimate.is_not(None), 1), (subtotal.is_not(None), 2), else_=3),
            CostEvent.created_at.desc(), CostEvent.id,
        )).label("position"),
    ).select_from(LlmRun).outerjoin(CostEvent, (
        CostEvent.llm_run_id == LlmRun.id
    ) & CostEvent.project_id.is_not_distinct_from(LlmRun.project_id)).where(scope).subquery()

    row = rows.c
    first = row.position == 1
    legacy_inference = row.calls.is_(None) & (row.provider != 'internal')
    known_inference = (row.calls > 0) & (row.position <= row.calls)
    inference = legacy_inference | known_inference
    priced = inference & row.estimate.is_not(None)
    deterministic = (row.provider == 'internal') & (row.model == 'deterministic_metric_answer') & (row.calls == 0)
    selected = inference | (deterministic & first) | (row.calls.is_(None) & (row.provider == 'internal'))

    def tokens(event_count, run_count):
        return func.sum(case(
            (row.calls.is_(None) & row.event_id.is_(None), run_count),
            (row.calls.is_(None), event_count),
            ((row.calls > 0) & run_count.is_not(None), case((first, run_count))),
            (known_inference, event_count),
        ))

    return select(
        func.count(row.event_id).label('event_count'),
        tokens(row.input_tokens, row.run_input).label('input_tokens'),
        tokens(row.output_tokens, row.run_output).label('output_tokens'),
        tokens(row.total_tokens, row.run_total).label('total_tokens'),
        func.sum(case((deterministic & first, cast(0, Numeric(24, 12))),
                      (selected, row.estimate))).label('estimate'),
        func.sum(case((inference, row.subtotal))).label('inference_subtotal'),
        func.sum(case((first & (row.calls > 0), row.calls), (legacy_inference, 1), else_=0)).label('inference_events'),
        func.sum(case((first & (row.calls > 0), row.calls), else_=0)).label('confirmed_calls'),
        _count(priced).label('priced'),
        _count(priced & row.cost_status.is_(None)).label('legacy_prices'),
        _count(known_inference & priced & (row.cost_status == 'estimated')).label('complete_calls'),
        _count(known_inference & priced & row.cost_status.is_(None)).label('legacy_priced_calls'),
        _count(known_inference & (row.cost_status == 'partial') & row.subtotal.is_not(None)).label('partial_calls'),
        _count((deterministic & first) | (row.calls.is_(None) & (row.provider == 'internal') & (row.estimate == 0))).label('known_zero'),
    ).select_from(rows), row.created_at


def _cost_summary(row):
    inference = row.inference_events or 0
    known = row.priced or 0
    unknown = inference - known
    legacy = row.legacy_prices or 0
    calls = row.confirmed_calls or 0
    complete = row.complete_calls or 0
    partial = row.partial_calls or 0
    legacy_calls = row.legacy_priced_calls or 0
    known_zero = row.known_zero or 0
    subtotal = row.inference_subtotal if inference else row.estimate
    if unknown:
        status = 'partial' if subtotal is not None else 'unavailable'
    elif row.estimate is None:
        status = 'not_measured'
    else:
        status = 'legacy_unverified' if legacy else 'complete'
    return dict(
        event_count=row.event_count,
        **{name: getattr(row, name) if inference or row.event_count and not known_zero else (getattr(row, name) or 0)
           for name in ('input_tokens', 'output_tokens', 'total_tokens')},
        estimated_cost_usd=row.estimate if not unknown else None, priced_subtotal_usd=subtotal,
        inference_events=inference, priced_inference_events=known, unpriced_inference_events=unknown,
        known_zero_events=known_zero, legacy_estimate_events=legacy, cost_status=status,
        complete_model_calls=complete, partial_model_calls=partial,
        unpriced_model_calls=calls - complete - partial - legacy_calls,
        pricing_coverage=known / inference if inference else None,
        verified_pricing_coverage=complete / calls if calls else None,
        actual_billed_cost_usd=None,
    )
