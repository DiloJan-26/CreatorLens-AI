"""Offline provider safety assertions; no real credentials, transports or accounts."""
from contextlib import contextmanager
from datetime import date, datetime, UTC, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4
import json
import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select, func
from app.extraction import policy, accounting, bounded_provider as provider
from app.core.access import provision, current_principal
from app.core.identity import Principal
from app.db.models.account import AppUser, ProviderOperation, BudgetAccount, DispatchOutbox
from app.db.repositories.project_repository import ProjectRepository
from app.db.repositories.job_repository import JobRepository
from app.services.account_usage import reserve, settle, balance
from app.services.execution_authority import ExecutionRejected, claim_phase, execution_scope, initialize_deadlines

URL = "https://www.youtube.com/watch?v=bounded_one"
OTHER = "https://www.youtube.com/watch?v=bounded_two"


def settings(**changes):
    values=dict(
        provider_emergency_stop=False, extraction_max_concurrent_operations=2,
        extraction_max_video_seconds=300, extraction_max_url_bytes=2048,
        extraction_max_response_bytes=16384, extraction_timeout_seconds=5,
        evidence_cache_max_age_seconds=86400,
        supadata_billing_tier="pro_monthly_prepaid", supadata_prepaid_verified=True,
        supadata_auto_recharge_disabled=True, supadata_api_key="offline-fixture-key",
        supadata_credit_pool="offline-fixture-pool", supadata_credit_limit=100,
        supadata_transcript_mode="native", provider_operation_ceiling_usd=".01",
        user_budget_usd="1", global_budget_usd="10", paid_requests_per_minute=1,
        transcript_language="en", transcript_fallback_language_list=["en"])
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.fixture
def unclaimed(db_session, monkeypatch):
    principal=Principal(str(uuid4()), str(uuid4()), 1)
    provision(db_session, principal)
    handle=current_principal.set(principal)
    project=ProjectRepository(db_session).create(project_id=str(uuid4()),content_1_url=URL,
        content_2_url=OTHER,content_1_platform="youtube",content_2_platform="youtube",status="created")["project_id"]
    reservation,_=reserve(db_session,principal,project,"bounded-request-1")
    job=JobRepository(db_session).create(project)
    reservation.job_id=job.id
    s=settings()
    initialize_deadlines(db_session, job, s)
    db_session.add(DispatchOutbox(id=job.id,reservation_id=reservation.id,task_name="creatorlens.ingest_project",argument=job.id,state="pending"))
    db_session.flush()
    original_configuration=policy.configuration
    monkeypatch.setattr(accounting,"configuration",lambda supplied:original_configuration(supplied,at=date(2026,11,14)))
    monkeypatch.setattr(provider,"configuration",lambda supplied:original_configuration(supplied,at=date(2026,11,14)))
    import app.services.provider_admission as general_admission
    monkeypatch.setattr(general_admission,"paid_configuration",lambda supplied,kind:Decimal(".01"))
    monkeypatch.setattr(accounting,"get_settings",lambda:s)
    monkeypatch.setattr(accounting,"enforce_rate",lambda *args:None)
    monkeypatch.setattr(provider,"get_settings",lambda:s)
    monkeypatch.setattr(provider,"enforce_provider_rate",lambda supplied:None)
    @contextmanager
    def database():
        yield db_session
        db_session.flush()
    monkeypatch.setattr(accounting,"database_session",database)
    from app.db.repositories import storage_repository

    @contextmanager
    def storage_transaction():
        with db_session.begin_nested():
            yield db_session

    monkeypatch.setattr(storage_repository, "database_session", storage_transaction)
    yield principal, project, reservation, job, s
    current_principal.reset(handle)


@pytest.fixture
def owned(db_session, unclaimed):
    _, _, reservation, job, config = unclaimed
    with execution_scope(claim_phase(db_session, job, reservation, "extraction", config, job.id)):
        yield unclaimed


def admit(db_session, owned, operation="metadata", slot="content_1"):
    principal,project,_,_,s=owned
    return accounting.admit(db_session,principal,project,slot,URL if slot=="content_1" else OTHER,"youtube",operation,settings=s,rate=False)


def preflight(db_session, owned, slot="content_1"):
    identifier=admit(db_session,owned,slot=slot)
    accounting.claim(db_session,identifier,owned[0])
    accounting.finish(db_session,identifier,"completed",verified_duration=30,response_status=200)
    db_session.flush()
    return identifier


@pytest.mark.parametrize("tier,cost,credits",[("free_prepaid","0",100),("pro_monthly_prepaid",".005666666667",3000)])
def test_verified_subscription_allocation_is_not_an_invoice(tier,cost,credits):
    price=policy.price_for("native_transcript",tier,at=date(2026,11,14))
    assert Decimal(price["allocated_unit_usd"])==Decimal(cost)
    assert price["included_credits"]==credits and price["quantity_per_request"]==1
    assert price["estimate_basis"]=="allocated_prepaid_subscription"


@pytest.mark.parametrize("op,tier,provider_name,at",[("generate","free_prepaid","supadata",date(2026,11,14)),("metadata","other","supadata",date(2026,11,14)),("metadata","free_prepaid","deepgram",date(2026,11,14)),("metadata","free_prepaid","supadata",date(2026,11,16)),("metadata","free_prepaid","supadata",date(2026,11,13))])
def test_unknown_operation_tier_provider_or_date_has_no_zero_price(op,tier,provider_name,at):
    with pytest.raises(HTTPException):policy.price_for(op,tier,provider=provider_name,at=at)


def test_overlapping_registry_periods_rejected(tmp_path):
    data=policy.registry();data["entries"].append(data["entries"][0])
    p=tmp_path/"prices.json";p.write_text(json.dumps(data))
    with pytest.raises(ValueError,match="Overlapping"):policy.registry(p)


@pytest.mark.parametrize("field,value",[("provider_emergency_stop",True),("supadata_api_key",None),("extraction_max_video_seconds",0),("extraction_max_response_bytes",0),("extraction_max_concurrent_operations",0),("extraction_timeout_seconds",0),("provider_operation_ceiling_usd","0"),("user_budget_usd","0"),("global_budget_usd","0"),("supadata_transcript_mode","auto"),("supadata_request_interval_ms",100),("paid_requests_per_minute",0)])
def test_missing_credentials_or_execution_bounds_fail_closed(field,value):
    with pytest.raises(HTTPException):policy.configuration(settings(**{field:value}))


@pytest.mark.parametrize("at",[date(2026,11,16),date(2030,1,1)])
def test_provider_plan_and_expired_prices_are_not_execution_prerequisites(at):
    from app.core.config import Settings
    s=Settings(_env_file=None,PROVIDER_EMERGENCY_STOP=False,SUPADATA_API_KEY="offline-only")
    assert policy.configuration(s,at=at) is None
    assert not s.supadata_prepaid_verified and not s.supadata_auto_recharge_disabled
    assert s.supadata_credit_limit==0 and not s.supadata_credit_pool and not s.supadata_billing_tier
    assert policy.observed_price(s,"metadata") is None


@pytest.mark.parametrize("value",[None,False,-1,0,301,float("nan"),float("inf"),"30"])
def test_untrusted_or_out_of_range_duration(value):
    with pytest.raises(policy.ExtractionSafetyError):policy.checked_duration(value,settings())


@pytest.mark.parametrize("url",["http://www.youtube.com/watch?v=a","https://evil.test/a.mp4","https://www.youtube.com.evil.test/watch?v=a","https://user:pass@youtube.com/watch?v=a","https://youtube.com:443/watch?v=a","https://youtube.com/channel/a"])
def test_urls_do_not_allow_files_credentials_redirects_or_playlists(url):
    with pytest.raises(policy.ExtractionSafetyError):policy.input_url(url,"youtube",settings())


@pytest.mark.parametrize("url,platform",[(URL,"youtube"),("https://www.instagram.com/reel/abc/","instagram"),("https://www.facebook.com/reel/1234/","facebook")])
def test_supported_public_video_platforms(url,platform,monkeypatch):
    expected=policy.input_url(url,platform,settings())
    assert expected.startswith("https://www.")
    from app.services import project_service
    monkeypatch.setattr(project_service,"get_settings",lambda:settings())
    assert project_service._normalized_cache_url(url)==expected


def test_preflight_required_and_attempts_are_durable(db_session,owned):
    with pytest.raises(HTTPException):admit(db_session,owned,"native_transcript")
    preflight(db_session,owned)
    first=admit(db_session,owned,"native_transcript")
    with pytest.raises(HTTPException):admit(db_session,owned,"native_transcript")
    accounting.claim(db_session,first,owned[0]);accounting.finish(db_session,first,"safe_failure");db_session.flush()
    second=admit(db_session,owned,"native_transcript")
    accounting.claim(db_session,second,owned[0]);accounting.finish(db_session,second,"safe_failure");db_session.flush()
    with pytest.raises(HTTPException):admit(db_session,owned,"native_transcript")
    assert db_session.scalar(select(func.count()).select_from(ProviderOperation))==3
    assert db_session.get(BudgetAccount,owned[0].user_id).reserved_usd==Decimal(".03")


def test_unknown_outcome_holds_credit_and_blocks_late_settlement(db_session,owned):
    preflight(db_session,owned)
    identifier=admit(db_session,owned,"native_transcript")
    accounting.claim(db_session,identifier,owned[0]);accounting.finish(db_session,identifier,"needs_reconciliation")
    assert not accounting.finish(db_session,identifier,"completed")
    assert balance(db_session,owned[0].user_id)["reserved"]==1
    with pytest.raises(HTTPException):settle(db_session,owned[2].id,"failed",verified_no_active_work=True)
    with pytest.raises(HTTPException):admit(db_session,owned,"native_transcript")
    row=db_session.get(ProviderOperation,identifier)
    assert row.provider_details["estimated_cost_usd"] is None
    assert row.provider_details["actual_billed_cost_usd"] is None


def test_completed_or_unavailable_requests_do_not_retry(db_session,owned):
    identifier=preflight(db_session,owned)
    assert not accounting.finish(db_session,identifier,"unavailable")
    identifier=admit(db_session,owned,"native_transcript")
    accounting.claim(db_session,identifier,owned[0]);accounting.finish(db_session,identifier,"unavailable")
    with pytest.raises(HTTPException):admit(db_session,owned,"native_transcript")


def test_usd_and_concurrency_remain_enforced_without_provider_credit_attestations(db_session,owned):
    s=owned[-1];s.supadata_credit_limit=1
    preflight(db_session,owned)
    # The old credit field is ignored; the existing USD reservation still gates work.
    s.global_budget_usd=".01"
    with pytest.raises(HTTPException):admit(db_session,owned,"native_transcript")
    s.global_budget_usd="10";s.extraction_max_concurrent_operations=1
    admit(db_session,owned,"native_transcript")
    with pytest.raises(HTTPException):admit(db_session,owned,slot="content_2")


def test_cross_user_slot_and_revoked_worker_cannot_admit(db_session,owned):
    principal,project,_,_,s=owned
    stranger=Principal(str(uuid4()),str(uuid4()),1);provision(db_session,stranger)
    with pytest.raises(HTTPException):accounting.admit(db_session,stranger,project,"content_1",URL,"youtube","metadata",settings=s,rate=False)
    with pytest.raises(HTTPException):accounting.admit(db_session,principal,project,"content_2",URL,"youtube","metadata",settings=s,rate=False)
    identifier=admit(db_session,owned)
    db_session.get(AppUser,principal.user_id).status="suspended";db_session.flush()
    with pytest.raises(ExecutionRejected, match="no longer authorized"):
        accounting.claim(db_session,identifier,principal)


def test_reanalysis_after_verified_closure_preserves_billed_exposure(db_session,owned):
    principal,_,reservation,_,s=owned
    identifier=admit(db_session,owned)
    accounting.claim(db_session,identifier,principal)
    assert accounting.finish(db_session,identifier,"unavailable",response_status=404)
    from app.services.execution_authority import current_execution, invalidate_execution
    assert invalidate_execution(db_session, current_execution.get())
    db_session.flush()
    settle(db_session,reservation.id,"failed",verified_no_active_work=True)
    project=ProjectRepository(db_session).create(project_id=str(uuid4()),content_1_url=URL,content_2_url=OTHER,content_1_platform="youtube",content_2_platform="youtube",status="created")["project_id"]
    new,_=reserve(db_session,principal,project,"bounded-request-2");job=JobRepository(db_session).create(project);new.job_id=job.id
    initialize_deadlines(db_session, job, s)
    db_session.add(DispatchOutbox(id=job.id,reservation_id=new.id,task_name="creatorlens.ingest_project",argument=job.id,state="pending"));db_session.flush()
    with execution_scope(claim_phase(db_session, job, new, "extraction", s, job.id)):
        another = accounting.admit(db_session,principal,project,"content_1",URL,"youtube","metadata",settings=s,rate=False)
        assert another != identifier
        assert db_session.get(BudgetAccount, principal.user_id).reserved_usd == Decimal(".02")
        assert db_session.get(ProviderOperation, identifier).state == "unavailable"


def test_usage_allowlist_has_no_credentials_or_raw_provider_data(db_session,owned):
    identifier=admit(db_session,owned)
    row=db_session.get(ProviderOperation,identifier)
    row.provider_details=dict(row.provider_details,raw_headers="never-export",url="private-url")
    public=accounting.public_operation(row)
    assert "raw_headers" not in public and "url" not in public and "source_key" not in public
    assert public["actual_billed_cost_usd"] is None and public["provider"]=="supadata"


def fake_transport(monkeypatch,handler):
    original=httpx.Client
    def client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        def streaming(request):
            response=handler(request)
            return httpx.Response(response.status_code,headers=response.headers,stream=httpx.ByteStream(response.content))
        kwargs["transport"]=httpx.MockTransport(streaming)
        return original(**kwargs)
    monkeypatch.setattr(provider.httpx,"Client",client)


def metadata():
    return {"platform":"youtube","type":"video","url":URL,"title":"Synthetic education", "media":{"duration":30},"stats":{"views":1234,"likes":20,"comments":3}}


@pytest.mark.parametrize("delayed_body", [False, True])
def test_configured_transport_bounds_preserve_uncertain_outcome(db_session, owned, monkeypatch, delayed_body):
    owned[-1].http_connect_timeout_seconds = 10
    owned[-1].extraction_timeout_seconds = 90
    calls = []

    def respond(request):
        calls.append(request)
        assert request.extensions["timeout"]["connect"] == 10
        assert request.extensions["timeout"]["read"] == 90
        if not delayed_body:
            raise httpx.ReadTimeout("synthetic-timeout")
        return httpx.Response(200, json=metadata())

    if delayed_body:
        ticks = iter((100, 191))
        monkeypatch.setattr(provider, "time", SimpleNamespace(monotonic=lambda: next(ticks, 191)))
    fake_transport(monkeypatch, respond)
    with pytest.raises(policy.ExtractionSafetyError) as error:
        provider.request(owned[1], "content_1", URL, "youtube", "metadata")
    assert error.value.failure.code == "PROVIDER_TIMEOUT"
    assert error.value.failure.reconciliation and not error.value.failure.retryable
    assert len(calls) == 1
    row = db_session.scalar(select(ProviderOperation))
    assert row.state == "needs_reconciliation" and row.provider_details["actual_billed_cost_usd"] is None


def test_native_metadata_transcript_pipeline_and_no_audio_fallback(db_session,owned,monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        if request.url.path.endswith("metadata"):return httpx.Response(200,json=metadata())
        assert request.url.params["mode"]=="native" and request.url.params["lang"]=="en"
        return httpx.Response(200,json={"lang":"en","content":[{"text":"Learn a specific topic today.","offset":0,"duration":8000}]})
    fake_transport(monkeypatch,handler)
    result=provider.extract(owned[1],"content_1","youtube",URL)
    assert len(calls)==2 and result.metadata.views==1234
    assert result.metadata.subscriber_count is None
    assert result.metadata.transcript_evidence["provenance"]["audio_language_verified"] is False
    assert result.metadata.transcript_language=="en" and provider.compatible_cache(result,owned[-1])
    assert all(op.state=="completed" for op in db_session.scalars(select(ProviderOperation)))


@pytest.mark.parametrize("outcome",["timeout","async","redirect","oversized","malformed","server_error"])
def test_uncertain_outcomes_never_poll_retry_or_fake_zero(db_session,owned,monkeypatch,outcome):
    calls=[]
    def handler(request):
        calls.append(request)
        if outcome=="timeout":raise httpx.ReadTimeout("fixture timeout")
        if outcome=="async":return httpx.Response(202,json={"jobId":"not-polled"})
        if outcome=="redirect":return httpx.Response(302,headers={"Location":"https://elsewhere.test"})
        if outcome=="oversized":return httpx.Response(200,content=b" "*20000)
        if outcome=="malformed":return httpx.Response(200,content=b"not-json")
        return httpx.Response(503)
    fake_transport(monkeypatch,handler)
    with pytest.raises(policy.ExtractionSafetyError):provider.request(owned[1],"content_1",URL,"youtube","metadata")
    assert len(calls)==1 and owned[2].state=="needs_reconciliation"
    row=db_session.scalar(select(ProviderOperation))
    assert row.reserved_quantity==1 and row.provider_details["actual_billed_cost_usd"] is None


@pytest.mark.parametrize("status",[400,401,402,403,404,429])
def test_confirmed_rejection_preserves_exposure_without_paid_retry(db_session,owned,monkeypatch,status):
    fake_transport(monkeypatch,lambda req:httpx.Response(status))
    assert provider.request(owned[1],"content_1",URL,"youtube","metadata") is None
    row=db_session.scalar(select(ProviderOperation))
    assert row.state=="unavailable" and row.reserved_quantity==1
    assert row.provider_details["actual_billed_cost_usd"] is None


def test_stale_running_operation_and_claim_only_crash_require_review(db_session,owned):
    from app.services.usage_reconciliation import mark_uncertain_operations
    identifier=admit(db_session,owned);accounting.claim(db_session,identifier,owned[0])
    row=db_session.get(ProviderOperation,identifier);row.created_at=datetime.now(UTC)-timedelta(minutes=20);db_session.flush()
    assert mark_uncertain_operations(db_session) == 0
    assert (owned[3].status, row.state) == ("EXTRACTING_METADATA", "running")
    owned[3].lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.flush()
    assert mark_uncertain_operations(db_session)==1 and row.state=="needs_reconciliation"
    assert not accounting.finish(db_session,identifier,"completed")


def test_duplicate_worker_delivery_claims_outbox_once(db_session,unclaimed,monkeypatch):
    from app.workers import owned_execution as worker
    @contextmanager
    def database():
        yield db_session
        db_session.flush()
    monkeypatch.setattr(worker,"get_settings",lambda:unclaimed[-1]);monkeypatch.setattr(worker,"database_session",database)
    outbox=db_session.get(DispatchOutbox,unclaimed[3].id);outbox.state="sent";db_session.flush()
    calls=[]
    @worker.owned_task("extraction")
    def run(job_id):calls.append(job_id);return {"status":"chunking"}
    assert run(unclaimed[3].id)=={"status":"chunking"}
    assert run(unclaimed[3].id)=={"status":"deduplicated"} and calls==[unclaimed[3].id]


@pytest.mark.parametrize("module,name,args",[("app.services.supadata_transcript_service","_fetch_transcript_payload",()),("app.services.apify_transcript_service","_run_actor",()),("app.services.transcription_service","transcribe_audio_url_with_deepgram",("https://private.test/audio",)),("app.extractors.youtube_extractor","fetch_youtube_info",(URL,)),("app.extractors.instagram_extractor","fetch_instagram_info",("https://instagram.com/reel/a/",)),("app.extractors.facebook_extractor","fetch_facebook_info",("https://facebook.com/reel/1/",))])
def test_legacy_network_paths_are_disabled_in_authenticated_mode(monkeypatch,module,name,args):
    import importlib
    import app.core.config as config
    monkeypatch.setattr(config,"get_settings",lambda:settings())
    function=getattr(importlib.import_module(module),name)
    # Internal keyword signatures are supplied explicitly; guards run before transport.
    if name=="_fetch_transcript_payload":
        with pytest.raises(policy.ExtractionSafetyError):function(url=URL,api_key="fixture",mode="auto",timeout_seconds=5)
    elif name=="_run_actor":
        import inspect
        parameters=inspect.signature(function).parameters
        values={key:("fixture" if "token" in key or "actor" in key else 5 if "timeout" in key else {}) for key in parameters}
        with pytest.raises(policy.ExtractionSafetyError):function(**values)
    else:
        with pytest.raises(policy.ExtractionSafetyError):function(*args)


@pytest.mark.parametrize("tier,interval",[("",1100),("pro_monthly_prepaid",1500)])
def test_provider_pacing_is_shared_without_an_account_pool(tier,interval):
    from app.extraction.dispatch_limit import enforce_provider_rate
    calls=[]
    class Redis:
        def set(self,key,value,**kwargs):calls.append((key,kwargs));return True
    enforce_provider_rate(settings(supadata_billing_tier=tier,supadata_request_interval_ms=interval),connection=Redis())
    assert calls[0][1]=={"nx":True,"px":interval}
    assert "offline-fixture-pool" not in calls[0][0]


def test_provider_pacing_outage_does_not_admit_work():
    from app.extraction.dispatch_limit import enforce_provider_rate
    class Down:
        def set(self,*args,**kwargs):raise ConnectionError("private details")
    with pytest.raises(policy.ExtractionSafetyError,match="no external request sent"):
        enforce_provider_rate(settings(),connection=Down())


def test_pre_send_retry_is_one_shared_slot_allowance(db_session,owned,monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        if request.url.path.endswith("metadata"):return httpx.Response(200,json=metadata())
        if len(calls)==2:raise httpx.PoolTimeout("local pool exhausted before send")
        return httpx.Response(200,json={"lang":"en","content":[{"text":"A synthetic explanation.","offset":0,"duration":5000}]})
    fake_transport(monkeypatch,handler)
    result=provider.extract(owned[1],"content_1","youtube",URL)
    assert len(calls)==3 and result.metadata.transcript_available
    operations=db_session.scalars(select(ProviderOperation).where(ProviderOperation.kind=="extraction").order_by(ProviderOperation.attempt)).all()
    assert [(op.attempt,op.state) for op in operations]==[(1,"safe_failure"),(2,"completed")]
    assert sum(op.reserved_quantity for op in operations)==2
    assert operations[0].provider_details["estimated_cost_usd"]=="0"
    assert operations[0].provider_details["known_billable_quantity"]==0


@pytest.mark.parametrize("duration",[None,0,301])
def test_metadata_duration_rejection_never_starts_transcription(db_session,owned,monkeypatch,duration):
    calls=[]
    def handler(request):
        calls.append(request);payload=metadata();payload["media"]["duration"]=duration
        return httpx.Response(200,json=payload)
    fake_transport(monkeypatch,handler)
    with pytest.raises(policy.ExtractionSafetyError):provider.extract(owned[1],"content_1","youtube",URL)
    assert len(calls)==1
    assert db_session.scalar(select(ProviderOperation)).state=="unavailable"


def test_provider_kill_switch_checked_before_any_transport_or_new_attempt(db_session,owned,monkeypatch):
    owned[-1].provider_emergency_stop=True
    monkeypatch.setattr(provider.httpx,"Client",lambda **kwargs:pytest.fail("Transport must not be constructed."))
    with pytest.raises(HTTPException):provider.request(owned[1],"content_1",URL,"youtube","metadata")
    assert db_session.scalar(select(func.count()).select_from(ProviderOperation))==0


def test_crash_before_first_provider_operation_is_reviewed(db_session, owned, monkeypatch):
    from app.services.usage_reconciliation import mark_uncertain_operations
    later = datetime.now(UTC) + timedelta(minutes=20)
    monkeypatch.setattr("app.services.usage_reconciliation.database_now", lambda _: later)
    assert mark_uncertain_operations(db_session, now=later) == 0
    assert owned[2].state=="needs_reconciliation" and balance(db_session,owned[0].user_id)["reserved"]==1
    assert owned[3].status=="FAILED" and owned[3].error_code=="EXECUTION_EXPIRED"


def test_compatible_cache_avoids_provider_requests(db_session,owned,monkeypatch):
    from app.services import project_service as service
    from app.models.video import VideoMetadata,VideoExtractionResult,TranscriptSegment
    from app.services.evidence_quality import validate_extraction
    result=validate_extraction(VideoExtractionResult(metadata=VideoMetadata(platform="youtube",url=URL,duration_seconds=30,views=1234,transcript_source="supadata_platform_captions",extraction_status="partial",transcript_evidence={"provenance":{"extraction_policy":policy.POLICY_VERSION}}),transcript_segments=[TranscriptSegment(segment_index=0,start_time=0,end_time=8,text="A synthetic cached explanation.")]))
    monkeypatch.setattr(service,"get_settings",lambda:owned[-1])
    monkeypatch.setattr(service,"_extract_url",lambda **kwargs:pytest.fail("Cache hit must not invoke a provider."))
    from app.db.models.extraction_receipt import ExtractionReceipt
    from app.db.repositories import storage_repository as storage

    @contextmanager
    def database():
        with db_session.begin_nested():
            yield db_session

    monkeypatch.setattr(storage, "database_session", database)
    from tests.integration.test_historical_source_admission import draft
    from app.services.execution_authority import execution_scope
    result.metadata.slot = "content_1"
    with execution_scope(None):
        source = draft(db_session, owned[0])
        item = storage.upsert_video_metadata(source, result.metadata, normalized_url=URL)
        storage.replace_transcript_segments(source, "youtube", item["id"], result.transcript_segments, slot="content_1")
        content, metadata_digest, transcript = service._cache_hashes(result)
        storage.update_content_cache_identity(item["id"], content_hash=content, metadata_hash=metadata_digest, transcript_hash=transcript)
    monkeypatch.setattr(service, "update_content_cache_observation", storage.update_content_cache_observation)
    assert service._extract_and_store_platform(owned[1],"content_1","youtube",URL)=="partial"
    receipt = db_session.get(ExtractionReceipt, (owned[3].id, "content_1"))
    assert receipt.reused_cache and receipt.reservation_id == owned[2].id
    assert db_session.scalar(select(func.count()).select_from(ProviderOperation))==0


def test_additive_migration_renders_postgresql_sql_and_one_head():
    import importlib.util
    from io import StringIO
    from pathlib import Path
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    root=Path(__file__).parents[2]
    config=Config(str(root/"alembic.ini"));config.set_main_option("script_location",str(root/"alembic"))
    assert ScriptDirectory.from_config(config).get_heads()==["20261214_0019"]
    spec=importlib.util.spec_from_file_location("extraction_revision",root/"alembic/versions/20261114_0013_extraction_accounting.py")
    revision=importlib.util.module_from_spec(spec);spec.loader.exec_module(revision)
    output=StringIO()
    context=MigrationContext.configure(dialect_name="postgresql",opts={"as_sql":True,"output_buffer":output})
    with Operations.context(context):revision.upgrade()
    sql=output.getvalue()
    assert "CREATE UNIQUE INDEX uq_provider_operations_operation_key" in sql
    assert "provider_quantity_nonnegative" in sql
    assert "DROP" not in sql and "UPDATE" not in sql and "DELETE" not in sql
    assert revision.down_revision=="20261114_0012"


@pytest.mark.parametrize("unknown",[False,True])
def test_worker_failure_preserves_unknowns_and_releases_only_known_inactive_work(db_session,owned,monkeypatch,unknown):
    from app.workers import job_runtime as runtime
    from app.workers.job_runtime import WorkerTaskFailedError
    identifier=admit(db_session,owned)
    accounting.claim(db_session,identifier,owned[0])
    accounting.finish(db_session,identifier,"needs_reconciliation" if unknown else "unavailable")
    @contextmanager
    def database():yield db_session;db_session.flush()
    monkeypatch.setattr(runtime,"get_settings",lambda:owned[-1])
    monkeypatch.setattr(runtime,"database_session",database)
    monkeypatch.setattr(runtime,"safe_worker_error",lambda exc,**kwargs:"Synthetic failure")
    with pytest.raises(WorkerTaskFailedError):
        runtime.retry_or_fail_job(SimpleNamespace(),job_id=owned[3].id,project_id=owned[1],exc=policy.ExtractionSafetyError("Synthetic failure"),error_code="TEST",fallback_message="Synthetic failure")
    assert owned[2].state==("needs_reconciliation" if unknown else "failed")
    assert balance(db_session,owned[0].user_id)["reserved"]==(1 if unknown else 0)
    assert db_session.get(BudgetAccount,owned[0].user_id).reserved_usd==Decimal(".01")


def test_pricing_review_adds_a_bounded_day_without_relabeling_history():
    old=policy.price_for("native_transcript","pro_monthly_prepaid",at=date(2026,11,14))
    current=policy.price_for("native_transcript","pro_monthly_prepaid",at=date(2026,11,15))
    assert old["pricing_policy"]=="extraction-prepaid-1.0.0"
    assert current["pricing_policy"]=="extraction-prepaid-1.0.1"
    assert current["allocated_unit_usd"]==old["allocated_unit_usd"]=="0.005666666667"
    with pytest.raises(HTTPException):policy.price_for("native_transcript","pro_monthly_prepaid",at=date(2026,11,16))


@pytest.mark.parametrize("field,value",[("supadata_billing_tier",""),("supadata_prepaid_verified",False),("supadata_auto_recharge_disabled",False),("supadata_credit_pool",""),("supadata_credit_limit",0)])
def test_legacy_account_attestations_do_not_block_owned_requests(db_session,owned,field,value):
    setattr(owned[-1],field,value)
    identifier=admit(db_session,owned)
    row=db_session.get(ProviderOperation,identifier)
    assert row.ceiling_usd==Decimal(".01")
    assert db_session.get(BudgetAccount,owned[0].user_id).reserved_usd==Decimal(".01")
    assert row.billing_pool is None and row.provider_details["actual_billed_cost_usd"] is None
    public=accounting.public_operation(row)
    assert public["reserved_credits"] is None and public["recorded_requests"]==1


def test_missing_pricing_preserves_unknown_cost_and_historical_budget(db_session,owned,monkeypatch):
    monkeypatch.setattr(policy,"observed_price",lambda *args:None)
    budget=db_session.get(BudgetAccount,owned[0].user_id);budget.reserved_usd=Decimal(".20")
    identifier=admit(db_session,owned)
    row=db_session.get(ProviderOperation,identifier)
    assert budget.reserved_usd==Decimal(".21")
    assert row.provider_details["cost_status"]=="pricing_unavailable"
    assert row.provider_details["estimated_cost_usd"] is None
    assert row.provider_details["actual_billed_cost_usd"] is None


def test_known_price_above_ceiling_is_rejected_before_reservation(db_session,owned,monkeypatch):
    monkeypatch.setattr(policy,"observed_price",lambda *args:{"allocated_unit_usd":".02"})
    with pytest.raises(HTTPException,match="exceeds"):admit(db_session,owned)
    assert db_session.get(BudgetAccount,owned[0].user_id).reserved_usd==0
    assert db_session.scalar(select(func.count()).select_from(ProviderOperation))==0


def test_generic_provider_route_cannot_bypass_per_slot_extraction(db_session,owned):
    from app.services import provider_admission
    # Even when configuration passes, generic extraction admission remains forbidden.
    from app.core.config import Settings
    s=Settings(_env_file=None,PROVIDER_EMERGENCY_STOP=False,SUPADATA_API_KEY="offline-only")
    # generic admit still rejects extraction, even when its configuration passes.
    with pytest.raises(HTTPException,match="provider-specific"):
        provider_admission.admit(db_session,owned[0],owned[1],"extraction",settings=s,rate=False)


def test_native_pipeline_uses_real_settings_without_account_attestations(db_session,owned,monkeypatch):
    from app.core.config import Settings
    actual=Settings(_env_file=None,PROVIDER_EMERGENCY_STOP=False,SUPADATA_API_KEY="offline-only")
    assert actual.transcript_language=="multi" and actual.transcript_fallback_language_list==["en","hi","ta"]
    monkeypatch.setattr(provider,"get_settings",lambda:actual)
    monkeypatch.setattr(accounting,"get_settings",lambda:actual)
    calls=[]
    def handler(request):
        calls.append(request)
        if request.url.path.endswith("metadata"):return httpx.Response(200,json=metadata())
        assert request.url.params["lang"]=="en" and request.url.params["mode"]=="native"
        return httpx.Response(200,json={"lang":"en","content":[{"text":"A synthetic explanation with native captions.","offset":0,"duration":8000}]})
    fake_transport(monkeypatch,handler)
    result=provider.extract(owned[1],"content_1","youtube",URL)
    assert len(calls)==2 and result.metadata.views==1234 and result.metadata.transcript_available
    assert result.metadata.transcript_evidence["provenance"]["requested_languages"]==["en"]
    rows=db_session.scalars(select(ProviderOperation)).all()
    assert len(rows)==2 and all(row.state=="completed" for row in rows)
    assert all(row.provider_details["estimated_cost_usd"] is None for row in rows)
    assert db_session.get(BudgetAccount,owned[0].user_id).reserved_usd==Decimal(".10")


def test_existing_credit_and_price_history_is_not_rewritten(db_session,owned,monkeypatch):
    old_id=preflight(db_session,owned)
    old=db_session.get(ProviderOperation,old_id)
    old.billing_pool="supadata:historical-pool"
    old.provider_details=dict(old.provider_details,pricing_policy="historical-policy",estimated_cost_usd="0.005666666667")
    before=dict(old.provider_details);db_session.flush()
    monkeypatch.setattr(policy,"observed_price",lambda *args:None)
    owned[-1].supadata_credit_limit=0
    new_id=admit(db_session,owned,"native_transcript")
    assert old.billing_pool=="supadata:historical-pool" and old.provider_details==before
    assert accounting.public_operation(old)["reserved_credits"]==1
    assert db_session.get(ProviderOperation,new_id).billing_pool is None
    assert db_session.get(BudgetAccount,owned[0].user_id).reserved_usd==Decimal(".02")


@pytest.mark.parametrize("raw,expected",[(487,487),(487.0,487),("487",487),(" 487.0 ",487),(0,0),("0",0),(None,None),(True,None),(-1,None),(1.2,None),("1.5K",None),("1,234",None),("1e3",None),(float("nan"),None),(float("inf"),None),(2**53,None)])
def test_public_metric_count_preserves_exact_wholes_and_missing(raw,expected):
    assert provider.public_count(raw)==expected


@pytest.mark.parametrize("comments,expected,status",[("8",8,"available"),(0,0,"available"),(None,None,"unavailable"),("8.5",None,"invalid")])
def test_native_metadata_preserves_returned_counts_dates_and_provenance(owned,monkeypatch,comments,expected,status):
    calls=[]
    def handler(request):
        calls.append(request)
        if request.url.path.endswith("metadata"):
            payload=metadata()
            payload.update(createdAt="2024-03-02T12:00:00Z",additionalData={"subscriberCount":"25000"})
            payload["stats"]={"views":"34021","likes":485.0,"comments":comments}
            return httpx.Response(200,json=payload)
        return httpx.Response(200,json={"lang":"en","content":[{"text":"A specific educational introduction.","offset":0,"duration":8000}]})
    fake_transport(monkeypatch,handler)
    result=provider.extract(owned[1],"content_1","youtube",URL)
    assert (result.metadata.views,result.metadata.likes,result.metadata.comments)==(34021,485,expected)
    assert result.metadata.upload_date=="2024-03-02" and result.metadata.subscriber_count==25000
    provenance=result.metadata.transcript_evidence["provenance"]
    assert provenance["metric_availability"]["comments"]==status
    assert provenance["metadata_mapping_version"]==provider.METADATA_MAPPING_VERSION
    assert len(calls)==2  # metadata plus native captions; no extra enrichment request.



@pytest.mark.parametrize(("denial", "expected"), [
    ("budget", "EXTRACTION_BUDGET_EXHAUSTED"),
    ("capacity", "EXTRACTION_CONCURRENCY_LIMIT"),
    ("rate", "RATE_LIMITED"),
    ("redis", "ADMISSION_UNAVAILABLE"),
])
def test_metadata_receipt_survives_transcript_admission_failure(
        db_session, unclaimed, monkeypatch, caplog, denial, expected):
    from app.core.request_limits import enforce_rate
    from app.services import project_service
    from app.workers import ingestion_tasks, job_runtime, owned_execution

    principal, project, reservation, job, config = unclaimed
    outbox = db_session.get(DispatchOutbox, job.id)
    outbox.state = "sent"
    monkeypatch.setattr(policy, "observed_price", lambda *args: None)

    @contextmanager
    def database():
        yield db_session
        db_session.flush()

    monkeypatch.setattr(owned_execution, "database_session", database)
    monkeypatch.setattr(job_runtime, "database_session", database)
    monkeypatch.setattr(project_service, "get_project_record", ProjectRepository(db_session).get)
    monkeypatch.setattr(project_service, "update_project_status", ProjectRepository(db_session).update_status)
    monkeypatch.setattr(project_service, "_cached_extraction_result", lambda _: None)

    if denial == "capacity":
        other = Principal(str(uuid4()), str(uuid4()), 1)
        provision(db_session, other)
        token = current_principal.set(other)
        try:
            competitor = ProjectRepository(db_session).create(
                project_id=str(uuid4()), content_1_url=URL, content_2_url=OTHER,
                content_1_platform="youtube", content_2_platform="youtube", status="created")
        finally:
            current_principal.reset(token)
        other_id = competitor["project_id"]
        other_reservation, _ = reserve(db_session, other, other_id, "existing")
        db_session.add(ProviderOperation(
            id=str(uuid4()), reservation_id=other_reservation.id, project_id=other_id,
            user_id=other.user_id, kind="extraction", slot="content_1", attempt=1,
            state="running", ceiling_usd=Decimal(".01"), operation_key=str(uuid4()),
            billing_pool=None, reserved_quantity=1, provider_details={},
        ))
        db_session.flush()

    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert request.url.path.endswith("/metadata")
        if denial == "capacity":
            config.extraction_max_concurrent_operations = 1
        if denial == "budget":
            config.user_budget_usd = ".01"
        return httpx.Response(200, json=metadata())

    class RateStore:
        def eval(self, *_args):
            if not calls:
                return 1, 60
            if denial == "redis":
                raise RuntimeError("synthetic-private-redis-error")
            return (2 if denial == "rate" else 1), 60

    monkeypatch.setattr(accounting, "enforce_rate",
                        lambda *args: enforce_rate(*args, connection=RateStore()))
    fake_transport(monkeypatch, handler)
    with pytest.raises(job_runtime.WorkerTaskFailedError):
        ingestion_tasks.ingest_project_task.run(job.id)

    operations = db_session.scalars(select(ProviderOperation).where(
        ProviderOperation.reservation_id == reservation.id)).all()
    assert calls == ["/v1/metadata"]
    assert len(operations) == 1 and operations[0].state == "completed"
    assert operations[0].provider_details["response_status"] == 200
    assert operations[0].provider_details["cost_status"] == "pricing_unavailable"
    assert operations[0].provider_details["estimated_cost_usd"] is None
    assert db_session.get(DispatchOutbox, "index:" + job.id) is None
    assert job.status == "FAILED" and job.error_code == expected
    assert "no automatic paid retry" in job.error_message
    assert reservation.state == "needs_reconciliation"
    assert balance(db_session, principal.user_id)["reserved"] == 1
    event = next(record for record in caplog.records if record.msg == "worker.operation_failed")
    assert event.failure.code == expected and event.failure.dispatch == "not_sent"
    assert event.failure.response_received is False
    assert event.failure.stage in {"rate_admission", "provider_admission"}
    assert event.failure.operation == "native_transcript" and event.failure.slot == "content_1"
    assert event.diagnostic_fields["job_id"] == job.id
    assert "synthetic-private-redis-error" not in job.error_message



def test_process_interrupt_is_preserved_after_existing_conservative_settlement(db_session, owned, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        raise KeyboardInterrupt()

    fake_transport(monkeypatch, handler)
    with pytest.raises(KeyboardInterrupt):
        provider.request(owned[1], "content_1", URL, "youtube", "metadata")
    operation = db_session.scalar(select(ProviderOperation))
    assert calls == ["/v1/metadata"]
    assert operation.state == "needs_reconciliation"
    assert owned[2].state == "needs_reconciliation"


@pytest.mark.parametrize("settlement_fails", [False, True], ids=["single-failure", "double-failure"])
def test_transport_failure_diagnostics_survive_reconciliation_write(
    db_session, owned, monkeypatch, caplog, settlement_fails,
):
    from app.core.logging import SafeEventFormatter, diagnostic_scope
    from app.db.models.account import UsageEvent

    principal, project_id, reservation, job, config = owned
    reservation.state = "processing"
    db_session.flush()
    primary = httpx.ReadTimeout("synthetic-private-transport-content")
    secondary = RuntimeError("synthetic-private-settlement-content")
    calls = []
    settlement_attempts = []
    original_event = accounting.event
    original_finish = accounting.finish_current

    @contextmanager
    def database():
        with db_session.begin_nested():
            yield db_session

    def event(session, user_id, kind, reference_id, *args, **kwargs):
        if settlement_fails and kind == "extraction_needs_reconciliation":
            # Exercise the actual state writes, then fail their transaction.
            session.flush()
            raise secondary
        return original_event(session, user_id, kind, reference_id, *args, **kwargs)

    def finish(*args, **kwargs):
        diagnostics_before_write = [record.msg for record in caplog.records]
        settlement_attempts.append((args, kwargs, diagnostics_before_write))
        return original_finish(*args, **kwargs)

    def transport(request):
        calls.append(request.url.path)
        raise primary

    monkeypatch.setattr(accounting, "database_session", database)
    monkeypatch.setattr(accounting, "event", event)
    monkeypatch.setattr(accounting, "finish_current", finish)
    fake_transport(monkeypatch, transport)

    expected = provider.ProviderReconciliationWriteFailed if settlement_fails else policy.ExtractionSafetyError
    formatter = SafeEventFormatter("worker", (config.supadata_api_key,))
    with diagnostic_scope(job_id=job.id, project_id=project_id):
        with pytest.raises(expected) as result:
            provider.extract(project_id, "content_1", "youtube", URL)
        records = [
            json.loads(formatter.format(record)) for record in caplog.records
            if record.name == provider.__name__ and getattr(record, "diagnostic_event", None)
        ]

    operation = db_session.scalar(select(ProviderOperation))
    assert calls == ["/v1/metadata"]
    assert len(settlement_attempts) == 1
    args, kwargs, prior_events = settlement_attempts[0]
    assert args == (operation.id, "needs_reconciliation")
    assert set(kwargs) == {"latency_ms"} and kwargs["latency_ms"] >= 0
    persisted_review = db_session.scalar(select(UsageEvent.id).where(
        UsageEvent.kind == "extraction_needs_reconciliation",
        UsageEvent.reference_id == operation.id,
    ))

    if settlement_fails:
        assert result.value.__cause__ is primary and result.value.settlement_error is secondary
        assert result.value.failure.code == "PROVIDER_TIMEOUT"
        assert result.value.settlement_failure.code == "PROVIDER_SETTLEMENT_FAILED"
        assert result.value.failure.provider_operation_id == result.value.settlement_failure.provider_operation_id == operation.id
        assert operation.state == "running" and reservation.state == "processing"
        assert operation.provider_details["settlement"] == "reserved"
        assert persisted_review is None
    else:
        assert result.value.__cause__ is primary
        assert operation.state == reservation.state == "needs_reconciliation"
        assert operation.provider_details["cost_status"] == "unknown_outcome_reserved"
        assert persisted_review is not None

    assert operation.reserved_quantity == 1 and operation.ceiling_usd == Decimal(".01")
    assert balance(db_session, principal.user_id)["reserved"] == 1
    for budget_id in ("global", principal.user_id):
        assert db_session.get(BudgetAccount, budget_id).reserved_usd == Decimal(".01")
    with pytest.raises(HTTPException) as replay:
        provider.extract(project_id, "content_1", "youtube", URL)
    assert replay.value.status_code == 409
    assert calls == ["/v1/metadata"] and len(settlement_attempts) == 1

    assert "extraction.primary_failure" in prior_events
    assert [record["event"] for record in records] == (
        ["extraction.primary_failure", "extraction.reconciliation_write_failed"]
        if settlement_fails else ["extraction.primary_failure"]
    )
    for record in records:
        assert record["provider_operation_id"] == operation.id
        assert record["job_id"] == job.id and record["reservation_id"] == reservation.id
        assert record["dispatch"] == record["outcome"] == "unknown"
        assert record["response_received"] is False and record["retryable"] is False
    assert records[0]["code"] == "PROVIDER_TIMEOUT"
    assert records[0]["stage"] == "provider_transport"
    assert records[0]["exceptions"][0]["exception_type"] == "ReadTimeout"
    if settlement_fails:
        assert records[1]["code"] == "PROVIDER_SETTLEMENT_FAILED"
        assert records[1]["stage"] == "reconciliation_write"
        assert records[1]["exceptions"][0]["exception_type"] == "RuntimeError"
    rendered = json.dumps(records)
    for private in (str(primary), str(secondary), config.supadata_api_key, URL):
        assert private not in rendered

    if settlement_fails:
        from app.services import execution_recovery
        from app.workers import job_runtime

        monkeypatch.setattr(job_runtime, "database_session", database)
        monkeypatch.setattr(execution_recovery, "database_session", database)
        with pytest.raises(job_runtime.WorkerTaskFailedError) as error:
            job_runtime.retry_or_fail_job(SimpleNamespace(), job_id=job.id, project_id=project_id,
                                          exc=result.value, error_code="INGESTION_FAILED", fallback_message="Extraction failed.")
        assert error.value.operation_error is result.value
        assert error.value.failure.code == job.error_code == "PROVIDER_TIMEOUT"
        assert error.value.__suppress_context__
        assert operation.state == "running" and reservation.state == "needs_reconciliation"
        recovery = execution_recovery.recover_job(job.id)
        assert (recovery.action, recovery.reconciliation_required, recovery.provider_exposure) == (
            "unchanged", True, "unresolved",
        )
        assert balance(db_session, principal.user_id)["reserved"] == 1
        assert all(private not in str(error.value) for private in (str(primary), str(secondary), config.supadata_api_key, URL))
