"""Durable service delivery. No document payloads or live transport composition."""

import asyncio
from dataclasses import dataclass,field
from hashlib import sha256
from uuid import UUID,uuid4
from core.coordination import transaction,require_actor,event
from core.jobs.runtime import JobConflict

MESSAGES={
 'budget_threshold':'Достигнут порог бюджета 80%. Проверьте раздел бюджета.',
 'job_failed':'Задание не завершено. Проверьте раздел операций.',
 'job_needs_reconciliation':'Нужна сверка API-расходов. Повторный платный вызов не разрешён.',
}

class DeliveryLeaseLost(RuntimeError):pass
class PermanentDeliveryError(RuntimeError):pass

@dataclass(frozen=True)
class Delivery:
    id:UUID
    token:UUID=field(repr=False)
    attempts:int
    message:dict
    @property
    def key(self):return 'ideco-service-v1:'+str(self.id)


class Notifications:
    def __init__(self,space):self.space=space

    def enqueue(self,*,actor=None,limit=100):
        if type(limit) is not int or not 1<=limit<=100:raise ValueError('Bounded batch required')
        with transaction(self.space.core) as db:
            if actor is not None:require_actor(db,actor,admin=True)
            rows=db.execute("""INSERT INTO ideco.notification_deliveries(id,event_id)
              SELECT gen_random_uuid(),e.id FROM ideco.outbox_events e
              WHERE e.kind=ANY(%s) AND NOT EXISTS(SELECT FROM ideco.notification_deliveries d WHERE d.event_id=e.id)
              ORDER BY e.created_at,e.id LIMIT %s ON CONFLICT(event_id) DO NOTHING RETURNING id""",
              (list(MESSAGES),limit)).fetchall()
            if actor is not None and rows:
                event(db,actor.user_id,'notifications_prepared','notifications-prepared:'+str(uuid4()),{'actor_id':str(actor.user_id),'count':len(rows)})
            return len(rows)

    def claim(self,*,seconds=30):
        if type(seconds) is not int or not 15<=seconds<=120:raise ValueError('Bounded lease required')
        with transaction(self.space.core) as db:
            db.execute("""UPDATE ideco.notification_deliveries SET status='failed',lease_token=NULL,lease_until=NULL,
               last_code='lease_exhausted',updated_at=clock_timestamp()
               WHERE status='running' AND lease_until<=clock_timestamp() AND attempts>=5*(redrives+1)""")
            row=db.execute("""SELECT d.*,e.kind,e.aggregate_id FROM ideco.notification_deliveries d
                 JOIN ideco.outbox_events e ON e.id=d.event_id
                 WHERE ((d.status IN ('queued','retry_wait') AND d.available_at<=clock_timestamp())
                    OR (d.status='running' AND d.lease_until<=clock_timestamp())) AND d.attempts<5*(d.redrives+1)
                 ORDER BY d.available_at,d.id FOR UPDATE OF d SKIP LOCKED LIMIT 1""").fetchone()
            if row is None:return None
            token=uuid4()
            db.execute("""UPDATE ideco.notification_deliveries SET status='running',attempts=attempts+1,
                lease_token=%s,lease_until=clock_timestamp()+make_interval(secs=>%s),updated_at=clock_timestamp() WHERE id=%s""",(token,seconds,row['id']))
            return Delivery(row['id'],token,row['attempts']+1,
                            {'event_id':str(row['event_id']),'kind':row['kind'],'record_id':str(row['aggregate_id']),
                             'text':MESSAGES.get(row['kind'],'Служебное событие требует проверки.')})

    @staticmethod
    def _lock(db,lease):
        row=db.execute("SELECT *,lease_until>clock_timestamp() AS live FROM ideco.notification_deliveries WHERE id=%s FOR UPDATE",(lease.id,)).fetchone()
        if row is None or row['status']!='running' or row['lease_token']!=lease.token or not row['live']:
            raise DeliveryLeaseLost('Delivery lease unavailable')
        return row

    def complete(self,lease,receipt):
        if not isinstance(receipt,str) or not 1<=len(receipt)<=256:raise ValueError('Bounded receipt required')
        with transaction(self.space.core) as db:
            self._lock(db,lease)
            db.execute("""UPDATE ideco.notification_deliveries SET status='delivered',lease_token=NULL,lease_until=NULL,
                receipt_hash=%s,last_code=NULL,updated_at=clock_timestamp() WHERE id=%s""",(sha256(receipt.encode()).hexdigest(),lease.id))

    def fail(self,lease,*,permanent=False):
        with transaction(self.space.core) as db:
            row=self._lock(db,lease)
            terminal=permanent or row['attempts']>=5*(row['redrives']+1)
            db.execute("""UPDATE ideco.notification_deliveries SET status=%s,lease_token=NULL,lease_until=NULL,last_code=%s,
               available_at=clock_timestamp()+make_interval(secs=>%s),updated_at=clock_timestamp() WHERE id=%s""",
               ('failed' if terminal else 'retry_wait','permanent_failure' if permanent else 'transport_outcome_unknown',
                min(300,5*2**min(row['attempts'],6)),lease.id))

    def list(self,actor):
        with transaction(self.space.core) as db:
            require_actor(db,actor,admin=True)
            rows=db.execute("""SELECT d.id,d.event_id,e.kind,e.aggregate_id,d.status,d.attempts,d.redrives,
               d.available_at,d.lease_until,d.last_code,d.updated_at FROM ideco.notification_deliveries d
               JOIN ideco.outbox_events e ON e.id=d.event_id ORDER BY d.created_at DESC,d.id DESC LIMIT 100""").fetchall()
            return [{k:str(v) if isinstance(v,UUID) else v for k,v in row.items()} for row in rows]

    def counts(self,actor):
        with transaction(self.space.core) as db:
            require_actor(db,actor,admin=True)
            return {r['status']:r['n'] for r in db.execute('SELECT status,count(*) AS n FROM ideco.notification_deliveries GROUP BY status').fetchall()}

    def redrive(self,actor,ident,expected_attempts):
        if type(expected_attempts) is not int or not 0<=expected_attempts<=20:raise ValueError('Invalid attempt revision')
        ident=UUID(str(ident))
        with transaction(self.space.core) as db:
            require_actor(db,actor,admin=True)
            row=db.execute('SELECT * FROM ideco.notification_deliveries WHERE id=%s FOR UPDATE',(ident,)).fetchone()
            if row is None or row['status']!='failed' or row['attempts']!=expected_attempts or row['redrives']>=3:
                raise JobConflict('Delivery cannot be redriven')
            db.execute("UPDATE ideco.notification_deliveries SET status='queued',redrives=redrives+1,available_at=clock_timestamp(),updated_at=clock_timestamp() WHERE id=%s",(ident,))
            event(db,ident,'notification_redrive',f'notification-redrive:{ident}:{row["redrives"]+1}',{'actor_id':str(actor.user_id)})


class Dispatcher:
    def __init__(self,queue,sink):
        if getattr(sink,'synthetic',False) is not True:raise ValueError('Only explicit local synthetic notification sinks are accepted')
        self.queue,self.sink=queue,sink

    def run_once(self):
        lease=self.queue.claim()
        if lease is None:return False
        try:
            receipt=asyncio.run(asyncio.wait_for(self.sink.send(lease.message,lease.key),timeout=10))
            self.queue.complete(lease,receipt)
        except DeliveryLeaseLost:pass
        except Exception as exc:
            try:self.queue.fail(lease,permanent=isinstance(exc,PermanentDeliveryError))
            except DeliveryLeaseLost:pass
        return True
