"""Metadata-only administration; every mutation refreshes trusted authorization."""

from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field
from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from core.access_admin import AccessAdmin
from core.contracts import Role
from core.notifications import Notifications


class AccessChange(BaseModel):
    model_config=ConfigDict(extra='forbid')
    organization_id:UUID
    expected_version:int=Field(ge=1)
    roles:list[Role]=Field(min_length=1,max_length=5)
    active:bool
    reason:str=Field(min_length=3,max_length=300)
    revoke:bool=False


class Redrive(BaseModel):
    model_config=ConfigDict(extra='forbid')
    expected_attempts:int=Field(ge=0,le=20)


def install(app,api,space,actor,page_actor,render):
    access=AccessAdmin(space)
    notifications=Notifications(space)

    @api.get('/admin/access')
    def access_list(after_org:UUID|None=None,after_user:UUID|None=None,current=Depends(actor)):
        return {'memberships':access.list(current,after_org=after_org,after_user=after_user),'audit':access.audit(current)}

    @api.post('/admin/access/{user_id}')
    def change_access(user_id:UUID,body:AccessChange,current=Depends(actor)):
        return access.update(current,user_id,body.organization_id,expected_version=body.expected_version,
                             roles=[r.value for r in body.roles],active=body.active,reason=body.reason,revoke=body.revoke)

    @app.get('/admin/access')
    def access_page(request:Request,after_org:UUID|None=None,after_user:UUID|None=None):
        current=page_actor(request)
        if current is None:return RedirectResponse('/login',status_code=303)
        members=access.list(current,after_org=after_org,after_user=after_user)
        return render(request,'access.html',current,members=members,audit=access.audit(current),
                      roles=[('user','Сотрудник'),('manager','Руководитель'),('admin','Администратор'),('methodology_owner','Владелец методологии')],
                      next_member=members[-1] if len(members)==50 else None,active='access')

    @api.get('/admin/notifications')
    def notification_list(current=Depends(actor)):
        return {'deliveries':notifications.list(current),'counts':notifications.counts(current),'transport':'not_configured'}

    @api.post('/admin/notifications/prepare')
    def prepare_notifications(current=Depends(actor)):
        return {'enqueued':notifications.enqueue(actor=current)}

    @api.post('/admin/notifications/{delivery_id}/redrive')
    def redrive_notifications(delivery_id:UUID,body:Redrive,current=Depends(actor)):
        notifications.redrive(current,delivery_id,body.expected_attempts)
        return {'queued':True}

    @app.get('/admin/notifications')
    def notification_page(request:Request):
        current=page_actor(request)
        if current is None:return RedirectResponse('/login',status_code=303)
        return render(request,'notifications.html',current,deliveries=notifications.list(current),
                      counts=notifications.counts(current),active='notifications')
