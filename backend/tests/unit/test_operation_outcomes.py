"""Independent checks for scoped runtime populations and recorded outcomes."""
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace
import pytest
from app.core.config import Settings
from app.db.repositories.llm_run_repository import LlmRunRepository
from app.db.repositories.cost_repository import CostRepository
from app.llm.operation_analytics import operation_analytics
from app.llm.operation_telemetry import outcome_metadata
from tests.unit.test_content_item_repository import _create_project
from tests.unit.test_operation_observability import record


def test_operation_filter_scopes_costs_timings_history_and_unknowns(db_session):
    project=_create_project(db_session)
    rag=record(db_session,project,cost=Decimal('.0044059'))
    diag=record(db_session,project,cost=Decimal('.0044059'),op='diagnostic_generation',latency=1500)
    metric=record(db_session,project,det=True)
    LlmRunRepository(db_session).complete(rag.id,telemetry=outcome_metadata('validated_answer',validation=SimpleNamespace(used_fallback=False,warnings=[])))
    LlmRunRepository(db_session).fail(diag.id,error_code='FIXTURE_QUOTA',telemetry=outcome_metadata('diagnostic_failed',failure_category='provider_limit'))
    # Legacy/missing outcome is deliberately not inferred from a completed status.
    history=record(db_session,project,cost=Decimal('.0044059'));history.operation_type=None
    record(db_session,_create_project(db_session),cost=Decimal('.0044059'))
    excluded=record(db_session,project,cost=Decimal('.0044059'));excluded.execution_mode='offline_evaluation'
    db_session.flush()
    health=operation_analytics(db_session,project)['reliability']
    assert health['recorded_operations']==4 and health['failed_operations']==1
    assert health['failure_rate']==.25 and health['outcomes']['unknown']==2
    assert health['failure_categories']=={'provider_limit':1}
    assert health['validation_assessed']==1 and health['validation_fallbacks']==0
    for operation,expected_id,duration in [('rag_assistant_generation',rag.id,9320),('diagnostic_generation',diag.id,1500),('deterministic_metric_answer',metric.id,None),('legacy_unclassified',history.id,9320)]:
        totals=CostRepository(db_session).summary(project_id=project,operation_type=operation)
        result=operation_analytics(db_session,project,operation_type=operation)
        assert totals['total_operations']==1
        assert totals['estimated_cost_usd']==(Decimal(0) if operation=='deterministic_metric_answer' else Decimal('.0044059'))
        assert result['latencies']['gemini_inference']['mean_ms']==duration
        assert result['reliability']['recorded_operations']==1
        assert len(result['daily'])==1 and result['daily'][0]['operations']==1
        assert [row['id'] for row in LlmRunRepository(db_session).list_recent(project_id=project,limit=1,operation_type=operation)]==[expected_id]
    assert CostRepository(db_session).summary(project_id=project,operation_type='semantic_feature_extraction')['total_operations']==0


def test_validation_outcomes_do_not_invent_historical_quality(db_session):
    project=_create_project(db_session)
    for outcome,fallback,warnings in [('validated_answer',False,[]),('validation_fallback',True,['private fixture']),('validation_warning',False,['private fixture'])]:
        row=record(db_session,project)
        LlmRunRepository(db_session).complete(row.id,telemetry=outcome_metadata(outcome,validation=SimpleNamespace(used_fallback=fallback,warnings=warnings)))
    for metadata in ({},{'outcome':['invalid'],'validation':{'used_fallback':False,'warning_count':-1}}):
        row=record(db_session,project);row.telemetry=metadata
    db_session.flush()
    result=operation_analytics(db_session,project)['reliability']
    assert result['validation_assessed']==3 and result['validation_fallbacks']==1
    assert result['validation_warning_operations']==2 and result['validation_warning_count']==2
    assert result['unknown_outcomes']==2 and result['classified_operations']==3
    assert 'private fixture' not in str(result)


def test_outcome_updates_preserve_policy_usage_and_requested_model(db_session):
    project=_create_project(db_session);row=record(db_session,project)
    repo=LlmRunRepository(db_session)
    repo.complete(row.id,telemetry={'policy_versions':{'context':'fixture-v1'},'deployment_revision':'abc1234'})
    repo.complete(row.id,telemetry=outcome_metadata('validation_fallback',validation=SimpleNamespace(used_fallback=True,warnings=['private'])))
    assert row.telemetry['policy_versions']=={'context':'fixture-v1'}
    assert row.telemetry['requested_model']=='gemini-3.5-flash-lite'
    assert row.telemetry['deployment_revision']=='abc1234'
    assert row.telemetry['usage']['input_tokens']==6803
    assert 'private' not in str(row.telemetry)


def test_release_revision_is_optional_validated_and_recorded(monkeypatch,db_session):
    from app.services import llm_observability_service as service
    from app.core import config
    assert Settings(_env_file=None).deployment_version is None
    settings=Settings(_env_file=None,DEPLOYMENT_VERSION='release-abc1234')
    monkeypatch.setattr(config,'get_settings',lambda:settings)
    monkeypatch.setattr(service,'is_database_configured',lambda:True)
    @contextmanager
    def database():yield db_session
    monkeypatch.setattr(service,'database_session',database)
    identifier=service.start_llm_run(project_id=_create_project(db_session),llm_provider='gemini',llm_model='fixture',prompt_name='fixture',prompt_version='1',operation_type='diagnostic_generation')
    assert LlmRunRepository(db_session).get(identifier)['telemetry']['deployment_revision']=='release-abc1234'


def test_rejected_no_call_does_not_require_reconciliation_or_refund(db_session,monkeypatch):
    from tests.unit.test_provider_admission import setup
    from app.services import provider_admission as admission
    from app.db.models.account import ProviderOperation, BudgetAccount
    user,project,reservation,settings=setup(db_session,monkeypatch)
    identifier=admission.admit(db_session,user,project,'semantic',slot='content_1',settings=settings)
    @contextmanager
    def database():yield db_session
    monkeypatch.setattr(admission,'database_session',database)
    admission.finish(identifier,known_response=False,known_not_invoked=True)
    assert db_session.get(ProviderOperation,identifier).state=='not_invoked'
    assert reservation.state!='needs_reconciliation'
    assert db_session.get(BudgetAccount,user.user_id).reserved_usd==Decimal('.1')


def test_unknown_operation_filters_fail_closed(db_session):
    with pytest.raises(ValueError):operation_analytics(db_session,operation_type='untrusted')
    with pytest.raises(ValueError):CostRepository(db_session).summary(operation_type='untrusted')
