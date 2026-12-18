"""Bounded local contention/failure drills. No live provider or capacity claims."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
from decimal import Decimal
from multiprocessing import get_context
from threading import Barrier, Event
from uuid import uuid4, UUID

import psycopg
import pytest

from agents.contracts import Brief, Draft
from core.billing.gateway import Gateway, ProviderReply
from core.billing.contracts import TokenUsage
from core.billing.ledger import Billing, BudgetExceeded
from core.errors import AccessDenied
from core.pipeline.engine import ReleaseBlocked
from db.postgres import Database
from tests.postgres.test_billing import billing, lease_job, LIMITS, balances
from tests.postgres.test_pipeline import pipeline_env, configured, create, drain
from web.service import Workspace

pytestmark = pytest.mark.postgres


def test_budget_exhaustion_stays_resumable_without_provider_dispatch(pipeline_env):
    system, space, ledger, _ = pipeline_env
    pipeline, provider = configured(pipeline_env,synthetic=True,release=False)
    with psycopg.connect(system[0]) as db:
        period = db.execute('SELECT id FROM ideco.budget_periods').fetchone()[0]
    ledger.set_limit(system[3][12],period,'category','partner',Decimal('0'))
    job,_ = create(pipeline_env,pipeline)
    drain(pipeline)
    current = space.queue.get(system[3][20],job.id)
    assert current.status.value=='blocked'
    assert any(step.error_code=='budget_exceeded' for step in current.steps)
    assert provider.calls==0
    assert all(r==0 for _,r in balances(system))
    ledger.set_limit(system[3][12],period,'category','partner',Decimal('100'))
    space.queue.retry_blocked(system[3][20],job.id)
    drain(pipeline)
    assert provider.calls==3
    assert space.queue.get(system[3][20],job.id).status.value=='blocked'  # release stays disabled


def test_multiple_owners_duplicate_submissions_and_six_workers(pipeline_env,record_testsuite_property):
    system, space, ledger, _ = pipeline_env
    pipeline, provider = configured(pipeline_env,synthetic=True,release=False)
    owners = [system[3][20],system[3][21]]
    with psycopg.connect(system[0]) as db:
        period = db.execute('SELECT id FROM ideco.budget_periods').fetchone()[0]
    ledger.set_limit(system[3][12],period,'user',f'{owners[1].organization_id}:{owners[1].user_id}',Decimal('100'))
    def submit(n):
        owner = owners[n % 2]
        job,_ = pipeline.store.create(owner,Brief(description='Учебный шлюз',product='шлюз'),(UUID(int=100),),f'load-{n//2}')
        return job.id,owner.user_id
    import time
    start=time.monotonic()
    with ThreadPoolExecutor(max_workers=8) as pool:
        submissions=list(pool.map(submit,list(range(12))*3))
    unique=dict(submissions)
    assert len(unique)==12
    def consume(_):
        for _ in range(250):
            if not pipeline.run_once():
                return
        raise AssertionError('Bounded worker did not drain')
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(consume,range(6)))
    assert provider.calls==36
    for ident,owner_id in unique.items():
        owner=next(a for a in owners if a.user_id==owner_id)
        other=next(a for a in owners if a.user_id!=owner_id)
        assert space.queue.get(owner,ident).status.value=='blocked'
        with pytest.raises(AccessDenied):
            space.queue.get(other,ident)
        with pytest.raises(ReleaseBlocked):
            pipeline.result(owner,ident)
    with psycopg.connect(system[0]) as db:
        assert db.execute('SELECT count(*) FROM ideco.jobs').fetchone()[0]==12
        assert db.execute('SELECT count(*) FROM ideco.pipeline_versions').fetchone()[0]==12
        assert db.execute('SELECT count(*) FROM ideco.provider_usage').fetchone()[0]==36
        assert db.execute('SELECT count(*) FROM ideco.budget_reservations').fetchone()[0]==36
        assert db.execute('SELECT count(*) FROM ideco.pipeline_stages WHERE step_key=\'generate\'').fetchone()[0]==12
        assert db.execute("SELECT count(*) FROM ideco.budget_accounts WHERE reserved_usd<>0 OR spent_usd>limit_usd").fetchone()[0]==0
    record_testsuite_property('local_jobs',12)
    record_testsuite_property('duplicate_submissions',36)
    record_testsuite_property('workers',6)
    record_testsuite_property('elapsed_seconds',round(time.monotonic()-start,3))


def test_eight_dispatches_contend_for_last_budget_without_overspend(system,billing):
    ledger,period,rate=billing
    ledger.set_limit(system[3][12],period,'category','partner',Decimal('0.30'))
    leases=[lease_job(system)[1] for _ in range(8)]
    barrier=Barrier(8)
    entered,release=Event(),Event()
    class Provider:
        calls=0
        async def generate(self,**kwargs):
            self.calls+=1
            entered.set()
            if not release.wait(20):
                raise TimeoutError('local test coordination expired')
            return ProviderReply(text='Synthetic reply',request_id='budget-winner',usage=TokenUsage(input_tokens=2,output_tokens=3))
    provider=Provider()
    def attempt(lease):
        barrier.wait(timeout=15)
        try:
            asyncio.run(Gateway(Billing(system[1]),{'synthetic':provider},data_policy=lambda *a:None).generate(lease,uuid4(),rate.id,'Synthetic',LIMITS))
            return 'paid'
        except BudgetExceeded:
            return 'denied'
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures=[pool.submit(attempt,l) for l in leases]
        try:
            assert entered.wait(15)
            done,pending=wait(futures,timeout=10)
            assert len(done)==7 and len(pending)==1
        finally:
            release.set()
        outcomes=[f.result(timeout=10) for f in futures]
    assert outcomes.count('paid')==1 and outcomes.count('denied')==7
    assert provider.calls==1
    assert all(spent==Decimal('0.08') and reserved==0 for spent,reserved in balances(system))


def _interrupted_worker(core_dsn,app_dsn,rate,point,ready,hold):
    # Spawned process: no inherited DB connection; only explicit test DSNs are used.
    space=Workspace(Database(core_dsn,role='ideco_core'),Database(app_dsn))
    pipeline,provider=configured((None,space,Billing(space.core),rate),synthetic=True,release=False)
    if point=='after_dispatch':
        class InterruptedProvider:
            async def generate(self,**kwargs):
                ready.set()
                hold.wait(30)
                raise TimeoutError('test process should have been terminated')
        # All existing gateway adapters share this injected gateway.
        pipeline.config.registry.get('generate').adapter.gateway.providers['anthropic']=InterruptedProvider()
    lease=space.queue.lease(uuid4())
    run=pipeline.store.run(lease)
    if point=='after_stage':
        pipeline._execute(lease,run)
    else:
        pipeline._invoke(lease,run,'generate',Draft)
    ready.set()
    hold.wait(30)


@pytest.mark.parametrize('point',['after_dispatch','after_settlement','after_stage'])
def test_terminated_worker_recovers_without_second_charge(pipeline_env,point):
    system,space,ledger,rate=pipeline_env
    pipeline,_=configured(pipeline_env,synthetic=True,release=False)
    job,_=create(pipeline_env,pipeline)
    assert pipeline.run_once()  # retrieval before the separate worker starts
    ctx=get_context('spawn')
    ready,hold=ctx.Event(),ctx.Event()
    child=ctx.Process(target=_interrupted_worker,args=(space.core._dsn,space.app._dsn,rate,point,ready,hold))
    child.start()
    try:
        assert ready.wait(20),f'Child did not reach {point}; exit={child.exitcode}'
        child.terminate()
        child.join(timeout=10)
        assert not child.is_alive() and child.exitcode!=0
    finally:
        if child.is_alive():
            child.kill()
            child.join(timeout=5)
    with psycopg.connect(system[0],autocommit=True) as db:
        db.execute("UPDATE ideco.job_steps SET lease_until=clock_timestamp()-interval '1 second' WHERE job_id=%s AND status='running'",(job.id,))
    restarted,provider=configured(pipeline_env,synthetic=True,release=False)
    if point=='after_dispatch':
        assert not restarted.run_once()
        assert space.queue.get(system[3][20],job.id).status.value=='needs_reconciliation'
        assert all(reserved>0 for _,reserved in balances(system))
        assert provider.calls==0
    else:
        assert restarted.run_once()
        assert provider.calls==0
        with psycopg.connect(system[0]) as db:
            assert db.execute('SELECT count(*) FROM ideco.provider_usage').fetchone()[0]==1
            assert db.execute('SELECT count(*) FROM ideco.pipeline_versions').fetchone()[0]==1


def test_hung_native_renderer_kills_real_process_and_never_saves_artifact(pipeline_env,monkeypatch):
    import signal
    import subprocess
    import sys
    from pathlib import Path
    from core.pipeline.design import OfficeRenderer
    import core.pipeline.design as module
    launched=[]
    real_popen=subprocess.Popen
    def hung_process(args,**kwargs):
        process=real_popen([sys.executable,'-c','import time; time.sleep(60)'],**kwargs)
        communicate=process.communicate
        def bounded(*args,timeout=None,**kwargs):
            return communicate(*args,timeout=0.1 if timeout is not None else None,**kwargs)
        process.communicate=bounded
        launched.append((process,Path(args[-1]).parent))
        return process
    monkeypatch.setattr(module.shutil,'which',lambda _:sys.executable)
    monkeypatch.setattr(module.subprocess,'Popen',hung_process)
    pipeline,provider=configured(pipeline_env,renderer=OfficeRenderer(),synthetic=True,release=False)
    job,_=create(pipeline_env,pipeline)
    drain(pipeline)
    assert len(launched)==1
    process,temporary=launched[0]
    assert process.poll()==-signal.SIGKILL and not temporary.exists()
    current=pipeline.space.queue.get(pipeline_env[0][3][20],job.id)
    assert current.status.value=='blocked'
    assert any(step.error_code=='renderer_timeout' for step in current.steps)
    assert provider.calls==3
    assert all(reserved==0 for _,reserved in balances(pipeline_env[0]))
    with psycopg.connect(pipeline_env[0][0]) as db:
        assert db.execute('SELECT count(*) FROM ideco.pipeline_artifacts').fetchone()[0]==0
    with pytest.raises(ReleaseBlocked):
        pipeline.result(pipeline_env[0][3][20],job.id)
