"""Real middleware and routers, fake verified Google sessions, isolated SQL/Redis."""
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.core.config import Settings
from app.core.identity import Principal
from app.core.access import provision,current_principal
from app.core.authentication_middleware import AuthenticationMiddleware
from app.db.repositories.project_repository import ProjectRepository
from app.db.repositories.evaluation_repository import EvaluationRepository
from app.db.models.account import AppUser
from tests.engineering_fixtures import FakeEngineeringRedis
from tests.unit.test_engineering_access import KEY

@pytest.fixture
def boundary(db_session,monkeypatch):
    from app.core import authentication_middleware,authenticated_access,engineering_access,config
    from app.api import engineering,evaluations,metrics,account
    from app.services import llm_observability_service
    settings=Settings(_env_file=None,ENVIRONMENT='test',ENGINEERING_ACCESS_KEY=KEY,REDIS_URL='redis://localhost:6379',
        SUPABASE_URL='https://auth.example',SUPABASE_JWT_ISSUER='https://auth.example/auth/v1',SUPABASE_JWKS_URL='https://auth.example/auth/v1/.well-known/jwks.json')
    a=Principal(str(uuid4()),str(uuid4()),1);b=Principal(str(uuid4()),str(uuid4()),1)
    principals={'a':a,'b':b,'a-new-session':replace(a,session_id=str(uuid4()))}
    for p in (a,b):provision(db_session,p)
    token=current_principal.set(b)
    try:project=ProjectRepository(db_session).create(project_id=str(uuid4()),content_1_url='one',content_2_url='two',content_1_platform='youtube',content_2_platform='youtube',status='created')['project_id']
    finally:current_principal.reset(token)
    @contextmanager
    def database():yield db_session;db_session.flush()
    for module in (authenticated_access,evaluations,account,llm_observability_service):monkeypatch.setattr(module,'database_session',database)
    for module in (authentication_middleware,engineering,account,config):monkeypatch.setattr(module,'get_settings',lambda:settings)
    monkeypatch.setattr(authenticated_access,'enforce_rate',lambda *a:None)
    monkeypatch.setattr(authenticated_access.verifier,'verify',lambda token,settings:principals[token])
    redis=FakeEngineeringRedis();monkeypatch.setattr(engineering_access,'client',lambda _:redis)
    monkeypatch.setattr(llm_observability_service,'is_database_configured',lambda:True)
    monkeypatch.setattr(evaluations,'evaluate_and_publish',lambda *a,**kw:pytest.fail('Read-only Engineering invoked an evaluation'))
    app=FastAPI();app.add_middleware(AuthenticationMiddleware)
    for router in (engineering.router,evaluations.router,metrics.cost_router,account.router):app.include_router(router)
    @app.get('/api/projects/{project_id}')
    def project_read(project_id:str):return {'id':project_id}
    with TestClient(app) as client:yield client,settings,redis,a,b,project,db_session


def headers(user='a'):return {'Authorization':'Bearer '+user}
def unlock(client,user='a'):return client.post('/api/engineering/unlock',headers=headers(user),json={'access_key':KEY})

@pytest.mark.parametrize('path,method',[('/api/engineering/access','GET'),('/api/engineering/unlock','POST'),('/api/engineering/lock','POST'),('/api/evaluations/datasets','GET'),('/api/metrics/cost','GET')])
def test_engineering_always_requires_google_identity(boundary,path,method):
    client,*_=boundary
    assert client.request(method,path).status_code==401

@pytest.mark.parametrize('path',['/api/evaluations/datasets','/api/evaluations/runs','/api/evaluations/runs/private','/api/metrics/cost'])
def test_direct_reads_are_denied_before_unlock(boundary,path):
    client,*_=boundary
    r=client.get(path,headers=headers());assert r.status_code==403
    assert r.headers['Cache-Control']=='private, no-store'


def test_one_unlock_opens_both_sections_without_promoting_account(boundary):
    client,settings,redis,a,b,project,session=boundary
    assert unlock(client).json()['expires_in']==1800
    assert client.get('/api/evaluations/datasets',headers=headers()).status_code==200
    assert client.get('/api/evaluations/runs',headers=headers()).status_code==200
    result=client.get('/api/metrics/cost',headers=headers())
    assert result.status_code==200 and result.json()['runs']==[]
    assert session.get(AppUser,a.user_id).role=='user'
    assert client.get('/api/engineering/access',headers=headers()) .json()['unlocked']
    assert not client.get('/api/engineering/access',headers=headers('b')).json()['unlocked']
    assert not client.get('/api/engineering/access',headers=headers('a-new-session')).json()['unlocked']


def test_lock_and_expiry_revoke_both_pages_server_side(boundary):
    client,settings,redis,*_=boundary
    unlock(client);assert client.post('/api/engineering/lock',headers=headers()).status_code==200
    for path in ('/api/evaluations/runs','/api/metrics/cost'):assert client.get(path,headers=headers()).status_code==403
    assert client.get('/api/account',headers=headers()).status_code==200  # Locking Engineering keeps Google sign-in active.
    unlock(client);redis.now+=1800
    for path in ('/api/evaluations/runs','/api/metrics/cost'):assert client.get(path,headers=headers()).status_code==403


def test_admin_also_needs_key_and_key_does_not_allow_writes_or_other_projects(boundary):
    client,settings,redis,a,b,project,session=boundary
    session.get(AppUser,a.user_id).role='admin';session.flush()
    assert client.get('/api/evaluations/runs',headers=headers()).status_code==403
    session.get(AppUser,a.user_id).role='user';session.flush()
    unlock(client)
    assert client.post('/api/evaluations/runs',headers=headers(),json={}).status_code==403
    assert client.post('/health/llm/test',headers=headers(),json={}).status_code==403
    assert client.get('/api/projects/'+project,headers=headers()).status_code==404
    assert client.get('/api/metrics/cost?project_id='+project,headers=headers()).status_code==404
    assert client.get('/api/projects/'+project,headers=headers('b')).status_code==200


def test_logout_revokes_unlock_and_google_session(boundary):
    client,*_=boundary;unlock(client)
    assert client.post('/api/account/logout',headers=headers()).status_code==200
    assert client.get('/api/engineering/access',headers=headers()).status_code==403
    assert client.get('/api/evaluations/runs',headers=headers()).status_code==403


def test_rotation_and_redis_outage_fail_closed(boundary):
    from pydantic import SecretStr
    client,settings,redis,*_=boundary;unlock(client)
    settings.engineering_access_key=SecretStr('new-engineering-secret-0123456789abcdef')
    assert client.get('/api/evaluations/runs',headers=headers()).status_code==403
    redis.failed=True
    assert client.get('/api/engineering/access',headers=headers()).status_code==503
    assert client.get('/api/metrics/cost',headers=headers()).status_code==503


def test_bounded_requests_never_echo_access_key(boundary):
    client,*_=boundary
    for body in ('not-json','{"access_key":2}','{"access_key":"'+KEY+'","extra":true}'):
        r=client.post('/api/engineering/unlock',headers={**headers(),'Content-Type':'application/json'},content=body)
        assert r.status_code==400 and KEY not in r.text
    r=client.post('/api/engineering/unlock',headers=headers(),content='x'*2049)
    assert r.status_code==413
    assert KEY not in str(client.get('/api/engineering/access',headers=headers()).json())


def test_only_bundled_benchmark_histories_are_exposed(boundary):
    client,settings,redis,a,b,project,session=boundary;repository=EvaluationRepository(session)
    rows=[]
    for name in ('creatorlens_core_v1','private-project-evaluation'):
        dataset=repository.create_dataset(name=name,version='1.0.0',source_path='offline-fixture')
        rows.append(repository.start_run(dataset_id=dataset.id,evaluator='fixture',total_cases=0))
    unlock(client)
    assert [r['id'] for r in client.get('/api/evaluations/runs',headers=headers()).json()]==[rows[0].id]
    assert client.get('/api/evaluations/runs/'+rows[0].id,headers=headers()).status_code==200
    assert client.get('/api/evaluations/runs/'+rows[1].id,headers=headers()).status_code==404
    assert repository.get_run(rows[1].id) is not None


def test_global_aggregate_path_never_queries_private_run_details(boundary,monkeypatch):
    from app.db.repositories.llm_run_repository import LlmRunRepository
    client,*_=boundary;unlock(client)
    monkeypatch.setattr(LlmRunRepository,'list_recent',lambda *a,**kw:pytest.fail('Global summary queried individual runs'))
    r=client.get('/api/metrics/cost',headers=headers())
    assert r.status_code==200 and r.json()['project_id'] is None and r.json()['runs']==[]


@pytest.mark.parametrize('role', ['user', 'admin'])
def test_cost_reporting_scopes_all_aggregates_to_owned_runtime_rows(boundary, role):
    from decimal import Decimal
    from sqlalchemy import delete
    from app.db.models.llm_observability import CostEvent
    from tests.unit.test_operation_observability import record

    client, _, _, a, b, b_project, session = boundary

    def project_for(principal):
        token = current_principal.set(principal)
        try:
            return ProjectRepository(session).create(project_id=str(uuid4()), content_1_url='one',
                content_2_url='two', content_1_platform='youtube', content_2_platform='youtube',
                status='created')['project_id']
        finally:
            current_principal.reset(token)

    a_paid, a_other = project_for(a), project_for(a)
    paid = record(session, a_paid, cost=Decimal('.0044059'), latency=8000)
    missing = record(session, a_other, latency=10000)
    session.execute(delete(CostEvent).where(CostEvent.llm_run_id == missing.id))
    record(session, a_other, det=True)
    record(session, b_project, op='diagnostic_generation', latency=30000)
    record(session, project_for(b), op='semantic_feature_extraction')
    record(session, None, op='diagnostic_generation')
    diagnostics = {
        'native_generation': {'thinking_level': 'medium', 'finish_reason': 'STOP', 'accepted_components': 3,
                              'rejected_components': 1, 'rejection_reasons': {'citation_scope': 1},
                              'suggestions': [{'operation': 2, 'requested': 2, 'delivered': 2}]},
        'answer_routing': {'operations': [{'kind': 'analysis', 'slots': ['content_1'],
                                           'presented': {'content_1': 1}}]},
    }
    paid.telemetry = {'outcome': 'validated_answer', **diagnostics}
    session.get(AppUser, a.user_id).role = role
    session.flush()

    assert unlock(client).status_code == unlock(client, 'b').status_code == 200
    response = client.get('/api/metrics/cost', headers=headers(), params={'owner_id': b.user_id})
    assert response.status_code == 200
    data = response.json()
    totals, analytics = data['totals'], data['analytics']
    assert data['project_id'] is None and data['runs'] == []
    assert (totals['total_operations'], totals['model_invocations'], totals['event_count']) == (3, 2, 2)
    assert totals['total_tokens'] == 2 * 7749
    assert totals['cost_status'] == 'partial' and totals['pricing_coverage'] == .5
    assert Decimal(totals['priced_subtotal_usd']) == Decimal('.0044059')
    assert analytics['operations'] == {'rag_assistant_generation': 2, 'deterministic_metric_answer': 1}
    assert analytics['latencies']['gemini_inference']['mean_ms'] == 9000
    assert analytics['reliability']['outcomes'] == {'validated_answer': 1, 'unknown': 2}
    [day] = analytics['daily']
    for field in ('total_tokens', 'event_count', 'unpriced_inference_events', 'cost_status', 'pricing_coverage',
                  'complete_model_calls', 'partial_model_calls', 'unpriced_model_calls', 'verified_pricing_coverage'):
        assert day[field] == totals[field]
    assert day['operations'] == 3 and day['model_invocations'] == 2

    scoped = client.get('/api/metrics/cost', headers=headers(), params={'project_id': a_paid}).json()
    assert scoped['totals']['total_operations'] == 1 and scoped['runs'][0]['id'] == paid.id
    assert {name: scoped['runs'][0]['telemetry'][name] for name in diagnostics} == diagnostics
    for operation, account_count, comparison_count in (
        ('rag_assistant_generation', 2, 1), ('deterministic_metric_answer', 1, 0),
        ('diagnostic_generation', 0, 0), ('semantic_feature_extraction', 0, 0),
    ):
        for project, expected in ((None, account_count), (a_paid, comparison_count)):
            params = {'operation_type': operation, **({'project_id': project} if project is not None else {})}
            filtered = client.get('/api/metrics/cost', headers=headers(), params=params).json()
            assert filtered['operation_type'] == operation and filtered['project_id'] == project
            assert filtered['totals']['total_operations'] == expected
            assert sum(filtered['analytics']['operations'].values()) == expected
            assert filtered['analytics']['reliability']['recorded_operations'] == expected
            assert len(filtered['runs']) == (expected if project is not None else 0)
    assert client.get('/api/metrics/cost', headers=headers(), params={'project_id': b_project}).status_code == 404
    other = client.get('/api/metrics/cost', headers=headers('b')).json()
    assert other['totals']['total_operations'] == 2
    assert other['analytics']['operations'] == {'diagnostic_generation': 1, 'semantic_feature_extraction': 1}


def test_only_admin_with_engineering_unlock_can_publish(boundary,monkeypatch):
    client,settings,redis,a,b,project,session=boundary
    from app.api import evaluations
    from app.evaluations.regression_runner import run_regression
    calls=[]
    def publish(name,**kwargs):
        calls.append(name)
        return run_regression(name,session=kwargs['session'],persist=True)
    monkeypatch.setattr(evaluations,'evaluate_and_publish',publish)
    assert client.post('/api/evaluations/runs',headers=headers(),json={'dataset':'creatorlens_ci_smoke_v1'}).status_code==403
    assert unlock(client).status_code==200
    assert client.post('/api/evaluations/runs',headers=headers(),json={'dataset':'creatorlens_ci_smoke_v1'}).status_code==403
    assert calls==[]
    session.get(AppUser,a.user_id).role='admin';session.flush()
    response=client.post('/api/evaluations/runs',headers=headers(),json={'dataset':'creatorlens_ci_smoke_v1'})
    assert response.status_code==200 and response.json()['persisted']
    assert calls==['creatorlens_ci_smoke_v1']
    client.get('/api/evaluations/runs',headers=headers())
    client.get('/api/evaluations/datasets',headers=headers())
    assert calls==['creatorlens_ci_smoke_v1']
