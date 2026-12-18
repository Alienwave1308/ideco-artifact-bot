"""Explicit administration of existing memberships, never identity provisioning."""

import psycopg
from uuid import UUID
from core.coordination import transaction, require_actor, event
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict


class AccessAdmin:
    def __init__(self,space):
        self.space=space

    def list(self,actor,*,after_org=None,after_user=None,limit=50):
        if type(limit) is not int or not 1<=limit<=100:
            raise ValueError('Bounded membership page required')
        if (after_org is None)!=(after_user is None):
            raise ValueError('Both cursor fields are required')
        with transaction(self.space.core) as db:
            require_actor(db,actor,admin=True)
            rows=db.execute("""SELECT m.user_id,m.organization_id,o.kind AS organization_kind,m.roles,m.active,
                     m.authz_version,(m.active AND u.active AND o.active) AS effective_active
                     FROM ideco.memberships m JOIN ideco.organizations o ON o.id=m.organization_id JOIN ideco.users u ON u.id=m.user_id
                     WHERE (%s::uuid IS NULL OR (m.organization_id,m.user_id)>(%s::uuid,%s::uuid))
                     ORDER BY m.organization_id,m.user_id LIMIT %s""",(after_org,after_org,after_user,limit)).fetchall()
            return [{**r,'user_id':str(r['user_id']),'organization_id':str(r['organization_id'])} for r in rows]

    def audit(self,actor):
        with transaction(self.space.core) as db:
            require_actor(db,actor,admin=True)
            rows=db.execute('SELECT * FROM ideco.access_audit ORDER BY created_at DESC,id DESC LIMIT 100').fetchall()
            return [{k:str(v) if isinstance(v,UUID) else v for k,v in r.items()} for r in rows]

    def update(self,actor,user_id,organization_id,*,expected_version,roles,active,reason,revoke=False):
        if (type(expected_version) is not int or expected_version<1 or type(active) is not bool
            or type(revoke) is not bool or not isinstance(reason,str) or not 3<=len(reason.strip())<=300
            or not isinstance(roles,(list,tuple)) or not 1<=len(roles)<=5
            or any(not isinstance(r,str) for r in roles) or len(roles)!=len(set(roles))):
            raise ValueError('Invalid access request')
        try:
            with transaction(self.space.core) as db:
                require_actor(db,actor,admin=True)
                result=db.execute('SELECT ideco.change_membership(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) AS v',
                        (actor.user_id,actor.organization_id,actor.authz_version,user_id,organization_id,
                         expected_version,list(roles),active,reason.strip(),revoke)).fetchone()['v']
                event(db,user_id,'access_changed','access:'+result['audit_id'],{'audit_id':result['audit_id']})
                return result
        except psycopg.errors.InsufficientPrivilege:
            raise AccessDenied() from None
        except psycopg.errors.SerializationFailure:
            raise JobConflict('Access revision changed') from None
        except psycopg.errors.CheckViolation:
            raise ValueError('Invalid roles or access request') from None
