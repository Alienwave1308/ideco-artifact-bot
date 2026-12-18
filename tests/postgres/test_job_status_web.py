from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict

from evaluation.rehearsal import configure, operator_event
from tests.postgres.test_pipeline import pipeline_env, drain
from tests.postgres.test_web import ORIGIN, login
from web.app import create_app
from web.config import WebConfig
from web.demo import IDENTITIES

pytestmark = pytest.mark.postgres


def test_question_and_changes_update_job_summary_without_status_change(pipeline_env, tmp_path):
    system, space, _, _ = pipeline_env
    pipeline = configure(space,tmp_path/'remote',setup=True,operator_params=conninfo_to_dict(system[0]))
    app = create_app(WebConfig(allow_demo=True,pipeline_enabled=True,identities=IDENTITIES),space,pipeline_config=pipeline.config)
    with TestClient(app,base_url=ORIGIN,client=('127.0.0.1',5000)) as client:
        login(client,'employee')
        created = client.post('/api/jobs',json={'task_kind':'generate','brief':'Учебный шлюз','product':'шлюз','source_ids':[str(UUID(int=900))]},headers={'Idempotency-Key':uuid4().hex})
        job = created.json()['id']
        drain(pipeline)
        task = client.get(f'/api/jobs/{job}/reviews').json()['reviews'][0]
        waiting = client.get(f'/api/jobs/{job}').json()
        assert waiting['presentation']['state'] == 'waiting_review'
        page = client.get(f'/jobs/{job}').text
        assert 'Ожидаем согласования' in page and 'id="retry-pipeline"' not in page
        assert 'Ожидаем согласования' in client.get('/workspace').text
        tokens = [waiting['presentation']['refresh_token']]
        for kind,state in [('question','needs_input'),('changes','needs_revision')]:
            operator_event(pipeline.config.jira_reviews.transport,task['issue_id'],kind)
            client.post(f"/api/reviews/{task['id']}/poll",json={})
            result = client.get(f'/api/jobs/{job}').json()
            assert result['status']=='blocked' and result['presentation']['state']==state
            assert result['presentation']['review_id']==task['id']
            tokens.append(result['presentation']['refresh_token'])
        assert len(set(tokens))==3
        assert 'Нужны правки' in client.get(f'/jobs/{job}').text
        assert client.get(f'/api/jobs/{job}/download/office').status_code==409
        login(client,'partner-b')
        assert client.get(f'/api/jobs/{job}').status_code==404
        assert client.get(f'/jobs/{job}').status_code==404


def test_concurrent_repeated_review_event_is_stored_once(pipeline_env,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import psycopg
    from agents.contracts import Brief
    from evaluation.rehearsal_remote import PersistentJira
    system,space,_,_=pipeline_env
    pipeline=configure(space,tmp_path/'remote',setup=True,operator_params=conninfo_to_dict(system[0]))
    actor=system[3][10]
    job,_=pipeline.store.create(actor,Brief(description='Учебный шлюз',product='шлюз'),(UUID(int=900),),uuid4().hex,jira_review=True)
    drain(pipeline)
    reviews=pipeline.config.jira_reviews
    task=reviews.list(actor,job.id)[0]
    event=operator_event(reviews.transport,task['issue_id'],'question')
    def repeat(_):
        PersistentJira(tmp_path/'remote').append(task['issue_id'],event)
        return reviews.poll(actor,task['id'])['state']
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert set(pool.map(repeat,range(16)))=={'needs_input'}
    with psycopg.connect(system[0]) as db:
        assert db.execute('SELECT count(*) FROM ideco.jira_review_events WHERE review_id=%s',(task['id'],)).fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM ideco.outbox_events WHERE kind='jira_review_state'").fetchone()[0]==1
    assert len(PersistentJira(tmp_path/'remote').snapshot(task['issue_id']).events)==1
    assert space.queue.get(actor,job.id).status.value=='blocked'
