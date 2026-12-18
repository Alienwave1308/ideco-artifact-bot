import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
import psycopg
import pytest
from core.notifications import Notifications, Dispatcher, DeliveryLeaseLost, PermanentDeliveryError
from core.coordination import transaction,event
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from evaluation.notification_sink import LocalNotificationSink
from web.service import Workspace

pytestmark=pytest.mark.postgres


def queue(system):return Notifications(Workspace(system[1],system[2]))


def seed(system,kind='budget_threshold'):
    ident=uuid4()
    with transaction(system[1]) as db:event(db,ident,kind,str(ident),{'private':'DO_NOT_SEND_THIS_PAYLOAD'})
    return ident


def ready(system):
    with psycopg.connect(system[0],autocommit=True) as db:
        db.execute("UPDATE ideco.notification_deliveries SET available_at=clock_timestamp()-interval '1 second',lease_until=CASE WHEN status='running' THEN clock_timestamp()-interval '1 second' ELSE NULL END")


def test_enqueue_projects_only_safe_events_and_is_idempotent(system,tmp_path):
    q=queue(system)
    seed(system);seed(system,'job_failed');seed(system,'job_succeeded')
    assert q.enqueue()==2 and q.enqueue()==0
    sink=LocalNotificationSink(tmp_path/'inbox')
    d=Dispatcher(q,sink)
    assert d.run_once() and d.run_once() and not d.run_once()
    delivered=LocalNotificationSink(tmp_path/'inbox').messages()
    assert len(delivered)==2 and 'DO_NOT_SEND_THIS_PAYLOAD' not in str(delivered)
    assert all(r['status']=='delivered' for r in q.list(system[3][12]))
    with pytest.raises(AccessDenied):q.list(system[3][20])
    with pytest.raises(AccessDenied):q.redrive(system[3][10],uuid4(),0)


def test_eight_workers_claim_one_delivery_once(system):
    q=queue(system);seed(system)
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(lambda _:q.enqueue(),range(8)))==1
        leases=list(pool.map(lambda _:q.claim(),range(8)))
    assert len([l for l in leases if l])==1


def test_crash_after_send_reuses_durable_idempotency_key_and_fences_old_ack(system,tmp_path):
    q=queue(system);seed(system);q.enqueue()
    first=q.claim()
    sink=LocalNotificationSink(tmp_path/'inbox')
    receipt=asyncio.run(sink.send(first.message,first.key))
    ready(system)
    second=q.claim()
    assert first.key==second.key and first.token!=second.token
    with pytest.raises(DeliveryLeaseLost):q.complete(first,receipt)
    assert asyncio.run(LocalNotificationSink(tmp_path/'inbox').send(second.message,second.key))==receipt
    q.complete(second,receipt)
    assert len(sink.messages())==1
    assert q.list(system[3][12])[0]['attempts']==2


def test_temporary_error_backoff_retry_limit_and_bounded_admin_redrive(system):
    q=queue(system);seed(system);q.enqueue()
    class Bad:
        synthetic=True
        async def send(self,*args):raise OSError('DO_NOT_PERSIST_TRANSPORT_SECRET')
    d=Dispatcher(q,Bad())
    for _ in range(5):
        assert d.run_once()
        assert not d.run_once()  # backoff or permanent exhaustion
        ready(system)
    row=q.list(system[3][12])[0]
    assert row['status']=='failed' and row['attempts']==5 and 'DO_NOT' not in str(row)
    q.redrive(system[3][12],row['id'],5)
    with pytest.raises(JobConflict):q.redrive(system[3][12],row['id'],5)
    assert q.list(system[3][12])[0]['status']=='queued'


def test_permanent_failure_never_auto_retries_and_live_sink_is_refused(system):
    q=queue(system);seed(system);q.enqueue()
    class Bad:
        synthetic=True
        async def send(self,*args):raise PermanentDeliveryError('invalid recipient')
    assert Dispatcher(q,Bad()).run_once()
    ready(system)
    assert not Dispatcher(q,Bad()).run_once()
    assert q.list(system[3][12])[0]['status']=='failed'
    with pytest.raises(ValueError):Dispatcher(q,object())


def test_notification_sql_remains_coordinator_only(system):
    with system[2].connect() as db:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):db.execute('SELECT * FROM ideco.notification_deliveries')


def _send_then_wait(core_dsn,app_dsn,inbox,ready_signal,hold_signal):
    from db.postgres import Database
    q=Notifications(Workspace(Database(core_dsn,role='ideco_core'),Database(app_dsn)))
    lease=q.claim()
    asyncio.run(LocalNotificationSink(inbox).send(lease.message,lease.key))
    ready_signal.set();hold_signal.wait(30)


def test_process_termination_after_send_keeps_single_persistent_message(system,tmp_path):
    from multiprocessing import get_context
    q=queue(system);seed(system);q.enqueue()
    ctx=get_context('spawn');signal,hold=ctx.Event(),ctx.Event()
    child=ctx.Process(target=_send_then_wait,args=(system[1]._dsn,system[2]._dsn,tmp_path/'inbox',signal,hold))
    child.start()
    try:
        assert signal.wait(20)
        child.terminate();child.join(timeout=10)
        assert not child.is_alive() and child.exitcode!=0
    finally:
        if child.is_alive():child.kill();child.join(timeout=5)
    ready(system)
    sink=LocalNotificationSink(tmp_path/'inbox')
    assert Dispatcher(q,sink).run_once()
    assert len(sink.messages())==1
    assert q.list(system[3][12])[0]['status']=='delivered'


def test_redrive_rounds_are_bounded_and_revoked_admin_cannot_resume(system):
    q=queue(system);seed(system);q.enqueue()
    class Bad:
        synthetic=True
        async def send(self,*args):raise PermanentDeliveryError('permanent')
    d=Dispatcher(q,Bad())
    for round in range(4):
        assert d.run_once()
        row=q.list(system[3][12])[0]
        if round<3:q.redrive(system[3][12],row['id'],row['attempts'])
    with pytest.raises(JobConflict):q.redrive(system[3][12],row['id'],row['attempts'])
    with psycopg.connect(system[0],autocommit=True) as db:
        db.execute('UPDATE ideco.memberships SET active=false WHERE user_id=%s',(system[3][12].user_id,))
    with pytest.raises(AccessDenied):q.redrive(system[3][12],row['id'],row['attempts'])
