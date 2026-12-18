from uuid import UUID, uuid4
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient

from core.access_admin import AccessAdmin
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from core.jobs.service import JobQueue
from core.contracts import JobRequest, TaskKind
from db.repositories import PostgresPrincipalDirectory
from web.service import Workspace
from web.app import create_app
from web.config import WebConfig, DemoIdentity
from tests.postgres.test_web import ORIGIN, login
from tests.postgres.test_billing import billing

pytestmark=pytest.mark.postgres


def service(system):
    return AccessAdmin(Workspace(system[1],system[2]))


def test_admin_changes_access_with_audit_and_optimistic_version(system):
    admin,_,_,actors=system
    access=service(system)
    before=access.list(actors[12])
    assert len(before)==5 and all('request' not in row for row in before)
    target=next(r for r in before if r['user_id']==str(actors[10].user_id))
    changed=access.update(actors[12],actors[10].user_id,actors[10].organization_id,
                          expected_version=target['authz_version'],roles=['user','manager'],active=True,reason='test-ticket-1')
    assert changed['authz_version']>target['authz_version']
    assert set(changed['roles'])=={'user','manager'}
    with pytest.raises(JobConflict):
        access.update(actors[12],actors[10].user_id,actors[10].organization_id,
                      expected_version=target['authz_version'],roles=['user'],active=False,reason='stale-request')
    audit=access.audit(actors[12])
    assert len(audit)==1 and audit[0]['reason']=='test-ticket-1'
    with psycopg.connect(admin) as db:
        assert db.execute('SELECT count(*) FROM ideco.access_audit').fetchone()[0]==1


@pytest.mark.parametrize('actor_id',[10,20,21,30])
def test_non_admin_cannot_enumerate_or_change_access(system,actor_id):
    access=service(system);actors=system[3]
    with pytest.raises(AccessDenied):access.list(actors[actor_id])
    with pytest.raises(AccessDenied):access.audit(actors[actor_id])
    with pytest.raises(AccessDenied):
        access.update(actors[actor_id],actors[10].user_id,actors[10].organization_id,expected_version=1,
                      roles=['user','admin'],active=True,reason='not-authorized')


@pytest.mark.parametrize('target,roles',[(12,['user']), (20,['partner','admin']), (10,['unknown']), (10,['manager'])])
def test_self_change_and_invalid_role_boundaries_are_denied(system,target,roles):
    a=system[3]
    with pytest.raises((AccessDenied,ValueError)):
        service(system).update(a[12],a[target].user_id,a[target].organization_id,expected_version=1,
                               roles=roles,active=True,reason='invalid-request')


def test_revoke_invalidates_running_job_and_channel_link_without_releasing_unknown_spend(system,billing):
    from tests.postgres.test_billing import lease_job,LIMITS,HASH,balances
    from integrations.channels.identity import Links
    links=Links(Workspace(system[1],system[2]),{'telegram':100})
    challenge=links.challenge(system[3][20],'telegram',777)
    links.consume('telegram',100,777,challenge['token'])
    # Access revocation must not act as billing forgiveness.
    ledger,_,rate=billing
    queue,lease=lease_job(system)
    hold=ledger.reserve(lease,uuid4(),rate.id,LIMITS,HASH)
    ledger.begin(hold.id,lease)
    a=system[3]
    access=service(system)
    access.update(a[12],a[20].user_id,a[20].organization_id,expected_version=a[20].authz_version,
                  roles=['partner'],active=False,reason='revoked-by-admin')
    with pytest.raises(AccessDenied):queue.get(a[20],lease.job_id)
    with pytest.raises(AccessDenied):links.resolve('telegram',100,777)
    queue.recover_expired()  # Cancellation is also a current-principal boundary.
    with pytest.raises((AccessDenied,RuntimeError)):ledger.cached(hold.id,lease)
    assert all(reserved>0 for _,reserved in balances(system))


def test_two_admins_cannot_concurrently_remove_each_others_authority(system):
    access=service(system);a=system[3]
    added=access.update(a[12],a[10].user_id,a[10].organization_id,expected_version=1,
                        roles=['user','admin'],active=True,reason='second-admin')
    fresh=PostgresPrincipalDirectory(system[2],a[10].organization_id).get_principal(a[10].user_id)
    def remove(pair):
        actor,target=pair
        try:
            access.update(actor,target.user_id,target.organization_id,expected_version=target.authz_version,
                          roles=['user'],active=False,reason='concurrent-removal')
            return 'changed'
        except (AccessDenied,JobConflict):return 'denied'
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(remove,[(a[12],fresh),(fresh,a[12])]))==['changed','denied']
    with psycopg.connect(system[0]) as db:
        assert db.execute("SELECT count(*) FROM ideco.memberships WHERE active AND 'admin'=ANY(roles)").fetchone()[0]==1


def test_sql_roles_cannot_bypass_narrow_admin_function_or_modify_audit(system):
    a=system[3]
    with system[1].connect() as db:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute('UPDATE ideco.memberships SET active=false')
    with system[2].connect() as db:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute('SELECT * FROM ideco.access_audit')
    with system[1].connect() as db:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute('DELETE FROM ideco.access_audit')
    # The definer function independently rejects a forged non-admin actor.
    with system[1].connect() as db:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute('SELECT ideco.change_membership(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                       (a[10].user_id,a[10].organization_id,1,a[20].user_id,a[20].organization_id,1,['partner'],False,'forged',False))


def test_access_http_csrf_revoke_session_and_rendering(system):
    a=system[3];space=Workspace(system[1],system[2])
    config=WebConfig(allow_demo=True,identities=tuple(DemoIdentity(str(k),str(k),v.user_id,v.organization_id) for k,v in a.items()))
    app=create_app(config,space)
    with TestClient(app,base_url=ORIGIN,client=('127.0.0.1',5000)) as staff,TestClient(app,base_url=ORIGIN,client=('127.0.0.1',5001)) as owner:
        login(owner,'10');login(staff,'12')
        assert staff.get('/admin/access').status_code==200
        target=next(r for r in staff.get('/api/admin/access').json()['memberships'] if r['user_id']==str(a[10].user_id))
        body={'organization_id':str(a[10].organization_id),'expected_version':target['authz_version'],'roles':['user'],'active':True,'reason':'<script>test</script>','revoke':True}
        assert staff.post(f'/api/admin/access/{a[10].user_id}',json=body,headers={'X-CSRF-Token':'wrong'}).status_code==403
        result=staff.post(f'/api/admin/access/{a[10].user_id}',json=body)
        assert result.status_code==200,result.text
        assert owner.get('/api/jobs').status_code==401
        assert '&lt;script&gt;' in staff.get('/admin/access').text
        login(staff,'20')
        assert staff.get('/api/admin/access').status_code==404
        assert staff.get('/admin/access').status_code==404


def test_notification_ui_does_not_dispatch_and_requires_admin_csrf(system):
    a=system[3];space=Workspace(system[1],system[2])
    config=WebConfig(allow_demo=True,identities=tuple(DemoIdentity(str(k),str(k),v.user_id,v.organization_id) for k,v in a.items()))
    app=create_app(config,space)
    with TestClient(app,base_url=ORIGIN,client=('127.0.0.1',5000)) as client:
        login(client,'12')
        assert client.get('/admin/notifications').status_code==200
        assert client.get('/api/admin/notifications').json()['transport']=='not_configured'
        assert client.post('/api/admin/notifications/prepare',json={},headers={'X-CSRF-Token':'wrong'}).status_code==403
        assert client.post('/api/admin/notifications/prepare',json={}).status_code==200
        login(client,'20')
        assert client.get('/api/admin/notifications').status_code==404
        assert client.post('/api/admin/notifications/prepare',json={}).status_code==404


def test_membership_pagination_is_stable_and_bounded(system):
    access=service(system);actor=system[3][12]
    first=access.list(actor,limit=2)
    second=access.list(actor,after_org=UUID(first[-1]['organization_id']),after_user=UUID(first[-1]['user_id']),limit=2)
    assert not {r['user_id'] for r in first}&{r['user_id'] for r in second}
    with pytest.raises(ValueError):access.list(actor,after_user=uuid4())


def test_sql_definer_requires_an_expected_version(system):
    a=system[3]
    with system[1].connect() as db:
        with pytest.raises(psycopg.errors.SerializationFailure):
            db.execute('SELECT ideco.change_membership(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                       (a[12].user_id,a[12].organization_id,1,a[10].user_id,a[10].organization_id,None,['user'],True,'missing-version',False))
