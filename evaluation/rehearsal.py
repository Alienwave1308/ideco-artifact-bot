"""Explicit fictional acceptance stand. Never reads model/bot keys or real DSNs.

This module is not a production launcher. All agents and Jira evidence are
synthetic, including after process restart, and cannot authorize final release.
"""

import argparse
from contextlib import contextmanager, closing
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event, Thread
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agents.bootstrap import configured_pipeline
from core.billing.contracts import RateCard
from core.billing.ledger import Billing
from core.coordination import transaction
from core.reviews.jira import JiraReviews
from core.reviews.poller import ReviewPoller
from db.postgres import Database
from db.repositories import PostgresPrincipalDirectory
from evaluation.rehearsal_agents import TEXT, SOURCE_ID, SyntheticProvider, manifests
from evaluation.rehearsal_remote import PersistentJira, private_directory
from integrations.jira.contracts import ReviewPolicy, ReviewEvent
from operations.recovery import allowed, dump, restore
from web.demo import cluster, IDENTITIES, configure_budget
from web.service import Workspace

ROOT_MARKER = ".ideco-rehearsal-v1"


def rate():
    return RateCard(id=uuid5(NAMESPACE_URL,"ideco-synthetic-rehearsal-v1"),provider="synthetic",model="rehearsal-v1",
                    input_usd=Decimal("0.000001"),output_usd=Decimal("0.000002"))


def configure(space, remote_root, *, setup=False, operator_params=None, renderer=None):
    space.assert_demo_database()
    if setup:
        if operator_params is None:
            raise ValueError("Explicit isolated provisioning connection required")
        allowed(operator_params)
        with psycopg.connect(**operator_params,autocommit=True) as db:
            with db.transaction():
                old = db.execute("SELECT content_sha256 FROM ideco.source_versions WHERE material_id=%s AND version=1",(SOURCE_ID,)).fetchone()
                if old and old[0] != sha256(TEXT.encode()).hexdigest():
                    raise ValueError("Fictional source ID already belongs to different content")
                if not old:
                    db.execute("INSERT INTO ideco.materials(id,organization_id,organization_kind,owner_id,visibility,status,kind,current_version) VALUES(%s,%s,'ideco',%s,'approved_external','approved','source',1)",(SOURCE_ID,UUID(int=1),UUID(int=10)))
                    db.execute("INSERT INTO ideco.source_versions(material_id,version,title,content_sha256) VALUES(%s,1,%s,%s)",(SOURCE_ID,"Учебный шлюз · приёмочный источник",sha256(TEXT.encode()).hexdigest()))
                    db.execute("INSERT INTO ideco.document_contents(material_id,version,content) VALUES(%s,1,%s)",(SOURCE_ID,TEXT))
        ledger = Billing(space.core)
        admin = PostgresPrincipalDirectory(space.app,UUID(int=1)).get_principal(UUID(int=12))
        with transaction(space.core) as conn:
            period = conn.execute("SELECT id FROM ideco.budget_periods WHERE starts_at<=clock_timestamp() AND ends_at>clock_timestamp()").fetchone()
        if period is None:
            configure_budget(space.core,space.app)
            with transaction(space.core) as conn:
                period = conn.execute("SELECT id FROM ideco.budget_periods WHERE starts_at<=clock_timestamp() AND ends_at>clock_timestamp()").fetchone()
        with transaction(space.core) as conn:
            accounts = conn.execute("SELECT kind,account_key,limit_usd FROM ideco.budget_accounts WHERE period_id=%s",(period["id"],)).fetchall()
        limits = {(r["kind"],r["account_key"]):r["limit_usd"] for r in accounts}
        if ("category","ideco") not in limits:
            allocations = sum(v for (k,_),v in limits.items() if k=="category")
            ledger.set_limit(admin,period["id"],"global","global",max(limits[("global","global")],allocations+Decimal("40")))
            ledger.set_limit(admin,period["id"],"category","ideco",Decimal("40"))
        user_key = f"{UUID(int=1)}:{UUID(int=10)}"
        if ("user",user_key) not in limits:
            ledger.set_limit(admin,period["id"],"user",user_key,Decimal("10"))
        ledger.register_rate(admin,rate())
    # A real key/provider/agent is not accepted by this composition boundary.
    # Composition must survive a revoked fictional employee. Authorization and
    # source access are checked with the current principal when a job runs.
    pipeline = configured_pipeline(space,Billing(space.core),manifests(rate()),{"synthetic":SyntheticProvider()},
                                   disclosure_approved=True,disclosure_policy_version="synthetic-rehearsal-only-v1",
                                   allowed_sources={(str(SOURCE_ID),1,sha256(TEXT.encode()).hexdigest())},
                                   release_enabled=False,renderer=renderer)
    reviews = JiraReviews(space,PersistentJira(remote_root),ReviewPolicy(project_key="LAB",label="synthetic-review",
                          done_status="done-id",reviewer_ids=("reviewer",),approver_ids=("product",)))
    pipeline.config = replace(pipeline.config,jira_reviews=reviews)
    return pipeline


def operator_event(remote, issue, kind):
    snapshot = remote.snapshot(issue)
    def append(action, actor, **fields):
        current = remote.snapshot(issue)
        item = ReviewEvent(sequence=len(current.events)+1,id=uuid4().hex,kind=action,actor_id=actor,
                           request=current.request,**fields)
        remote.append(issue,item)
        return item
    if kind == "question":
        return append("question","reviewer",text="К какой версии относится учебный материал?")
    if kind == "answer":
        answered = {e.question_id for e in snapshot.events if e.kind=="answer"}
        question = next((e for e in snapshot.events if e.kind=="question" and e.id not in answered),None)
        if question is None:
            raise ValueError("No unanswered synthetic question")
        return append("answer","product",question_id=question.id,text="Учебная версия 22. "+TEXT)
    if kind == "changes":
        data = TEXT.encode()
        remote.put_attachment(issue,"correction",data)
        return append("changes","reviewer",text="Исправленный учебный текст приложен.",attachment_id="correction",
                      artifact_hash=sha256(data).hexdigest(),filename="rehearsal-correction.txt",mime="text/plain")
    if kind == "approve":
        files = remote.result_attachments(issue)
        fields = dict(attachment_id=files[0],pdf_attachment_id=files[1],artifact_hash=snapshot.request.artifact_hash,pdf_hash=snapshot.request.pdf_hash)
        append("review_pass","reviewer",text="Синтетическое ревью завершено.",**fields)
        result = append("approve","product",text="Синтетическое подтверждение продакта.",**fields)
        remote.set_status(issue,"done-id")
        return result
    raise ValueError("Unknown synthetic operator action")


def database_digest(params):
    # Includes every application table and bytea hash, not only material counts.
    from datetime import date
    def value(v):
        if isinstance(v,(bytes,memoryview)):
            return {"bytes_sha256":sha256(bytes(v)).hexdigest()}
        if isinstance(v,(datetime,date,Decimal,UUID)):
            return str(v)
        raise TypeError("Unsupported backup proof value")
    result = {}
    with psycopg.connect(**params) as db:
        db.execute("SET TIME ZONE 'UTC'")
        names = db.execute("SELECT tablename FROM pg_tables WHERE schemaname='ideco' ORDER BY tablename").fetchall()
        for (name,) in names:
            rows = db.execute(sql.SQL("SELECT to_jsonb(t) FROM ideco.{} t").format(sql.Identifier(name))).fetchall()
            encoded = sorted(json.dumps(r[0],sort_keys=True,default=value) for r in rows)
            result[name] = {"rows":len(rows),"sha256":sha256("\n".join(encoded).encode()).hexdigest()}
    return result


def recovery_check(params, remote_root, destination, pg_bin):
    allowed(params)
    target = "ideco_test_rehearsal_restore_"+uuid4().hex
    source_manifest = database_digest(params)
    destination = Path(destination)
    if destination.exists():
        raise ValueError("A new backup directory is required")
    destination.mkdir(parents=True,mode=0o700)
    manifest = dump(params,destination/"database.dump",pg_bin)
    remote = PersistentJira(remote_root)
    restored_remote = PersistentJira(destination/"remote")
    import sqlite3
    with closing(sqlite3.connect(remote.path)) as source, closing(sqlite3.connect(restored_remote.path)) as sink:
        source.backup(sink)
    created = False
    try:
        with psycopg.connect(**params,autocommit=True) as db:
            db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target)))
            created = True
        restored = params | {"dbname":target}
        proof = restore(restored,destination/"database.dump",manifest,pg_bin)
        matches = database_digest(restored)==source_manifest
        with remote._db() as a, restored_remote._db() as b:
            remote_matches = (a.execute("SELECT * FROM issues ORDER BY id").fetchall()==b.execute("SELECT * FROM issues ORDER BY id").fetchall()
                              and a.execute("SELECT * FROM files ORDER BY issue_id,id").fetchall()==b.execute("SELECT * FROM files ORDER BY issue_id,id").fetchall())
        if not matches or not remote_matches:
            raise RuntimeError("Restore proof mismatch")
        restored_space = Workspace(Database(make_conninfo(**(restored|{"user":"ideco_core"})),role="ideco_core"),
                                   Database(make_conninfo(**(restored|{"user":"ideco_app"}))))
        restored_space.assert_demo_database()
        return {"database_match":matches,"remote_match":remote_matches,"tables":len(source_manifest),
                "counts":{k:v["rows"] for k,v in source_manifest.items()},"backup_sha256":proof["backup_hash"]}
    finally:
        if created:
            with psycopg.connect(**params,autocommit=True) as db:
                db.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target)))


def state_directory(path):
    return private_directory(path,ROOT_MARKER,"synthetic-only-rehearsal-v1")


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    if path.is_symlink() or temporary.is_symlink():
        raise ValueError("Invalid rehearsal state file")
    temporary.write_text(json.dumps(value))
    temporary.chmod(0o600)
    temporary.replace(path)


@contextmanager
def exclusive(root):
    import fcntl
    path = root/"instance.lock"
    if path.is_symlink():
        raise ValueError("Invalid instance lock")
    with path.open("a") as lock:
        path.chmod(0o600)
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Rehearsal instance is already running") from None
        yield


def active(root):
    path=root/"active.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("No active synthetic stand")
    value=json.loads(path.read_text())
    if value.get("protocol") != "synthetic-rehearsal-v1" or value.get("root") != str(root):
        raise ValueError("Unknown rehearsal metadata")
    os.kill(value["pid"],0)
    return value


def parameters(value, user):
    raw=value["database"]
    if raw.get("dbname") != "ideco_demo_local" or not raw.get("host","").startswith(("/private/tmp/ideco-web-","/tmp/ideco-web-")):
        raise ValueError("Only the stand's private local PostgreSQL is allowed")
    if user not in {"ideco_app","ideco_core","ideco_demo_admin"}:
        raise ValueError("Invalid stand role")
    return {"host":raw["host"],"hostaddr":"","port":5432,"dbname":raw["dbname"],
            "user":user,"connect_timeout":3,"passfile":raw["passfile"]}


def from_active(root):
    value=active(root)
    return value,Workspace(Database(make_conninfo(**parameters(value,"ideco_core")),role="ideco_core"),
                           Database(make_conninfo(**parameters(value,"ideco_app"))))


def renderer(image):
    if image:
        from core.pipeline.isolated_renderer import ContainerRenderer
        return ContainerRenderer(image)
    from core.pipeline.design import OfficeRenderer
    return OfficeRenderer()


def preflight(image=None):
    import shutil
    pg=shutil.which("initdb") or ("/opt/homebrew/opt/postgresql@17/bin/initdb" if Path("/opt/homebrew/opt/postgresql@17/bin/initdb").is_file() else None)
    office=shutil.which("soffice") or shutil.which("libreoffice")
    docker=shutil.which("docker")
    result={"postgres":bool(pg),"native_renderer":bool(office),"docker_cli":bool(docker),
            "mode":"isolated-oci" if image else "native-synthetic-only","live_services":False}
    if not pg or (not image and not office):
        raise ValueError("PostgreSQL and the selected renderer must be available")
    if image:
        renderer(image)  # validates the digest, never fetches an image
        if not docker:
            raise ValueError("Docker is unavailable; isolated rendering cannot be claimed")
        subprocess.run([docker,"--host=unix:///var/run/docker.sock","image","inspect",image],
                       check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
    return result


def worker(root):
    value,space=from_active(root)
    pipeline=configure(space,root/"remote",renderer=renderer(value.get("renderer_image")))
    poller=ReviewPoller(pipeline.config.jira_reviews,interval_seconds=2)
    stopped=Event()
    from core.operations import Operations
    operations=Operations(space)
    signal.signal(signal.SIGTERM,lambda *_:stopped.set())
    signal.signal(signal.SIGINT,lambda *_:stopped.set())
    while not stopped.is_set():
        try:
            operations.heartbeat(pipeline.worker_id)
            poller.run_once()
            pipeline.run_once()
        except (psycopg.Error,OSError):
            stopped.wait(1)
        stopped.wait(0.15)


def serve(root,port,image=None):
    import uvicorn
    from web.app import create_app
    from web.config import WebConfig

    preflight(image)
    if not 1024 <= port <= 65535:
        raise ValueError("Explicit unprivileged loopback port required")
    with exclusive(root),cluster(root/"database") as space:
        dbparams=conninfo_to_dict(space.core._dsn)
        operator=dbparams|{"user":"ideco_demo_admin"}
        pipeline=configure(space,root/"remote",setup=True,operator_params=operator,renderer=renderer(image))
        value={"protocol":"synthetic-rehearsal-v1","root":str(root),"pid":os.getpid(),
               "instance":uuid4().hex,"database":{k:dbparams[k] for k in ("host","dbname","passfile")},
               "renderer_image":image,"worker_pid":None,"last_control":None,"port":port}
        write_json(root/"active.json",value)
        app=create_app(WebConfig(allow_demo=True,origin=f"http://127.0.0.1:{port}",identities=IDENTITIES,
                                 pipeline_enabled=True,worker_enabled=False,review_polling_enabled=False),
                       space,pipeline_config=pipeline.config)
        server=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=port,proxy_headers=False,
                                             access_log=False,log_level="warning"))
        stopped=Event()
        def launch():
            env={"PATH":os.environ.get("PATH",""),"LANG":"C.UTF-8","PYTHONDONTWRITEBYTECODE":"1"}
            return subprocess.Popen([sys.executable,"-m","evaluation.rehearsal","worker","--state-dir",str(root)],
                                    cwd=Path(__file__).resolve().parents[1],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        child=launch()
        value["worker_pid"]=child.pid
        write_json(root/"active.json",value)
        def stop_child():
            nonlocal child
            if child is not None:
                child.terminate()
                try:
                    child.wait(timeout=55)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
                child=None
                value["worker_pid"]=None
        def control_loop():
            nonlocal child
            while not stopped.wait(0.15):
                if child is not None and child.poll() is not None:
                    child=None
                    value["worker_pid"]=None
                    write_json(root/"active.json",value)
                control=root/"control.json"
                if not control.is_file() or control.is_symlink():
                    continue
                command=json.loads(control.read_text())
                if command.get("instance") != value["instance"] or command.get("id")==value["last_control"]:
                    continue
                if command.get("action") in {"stop-worker","stop"}:
                    stop_child()
                elif command.get("action")=="start-worker" and child is None:
                    child=launch()
                    value["worker_pid"]=child.pid
                if command.get("action")=="stop":
                    server.should_exit=True
                value["last_control"]=command["id"]
                write_json(root/"active.json",value)
        controller=Thread(target=control_loop,daemon=True)
        controller.start()
        print(f"Synthetic acceptance stand: http://127.0.0.1:{port}",flush=True)
        try:
            server.run()
        finally:
            stopped.set()
            controller.join(timeout=60)
            stop_child()
            (root/"active.json").unlink(missing_ok=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=["preflight","serve","worker","status","event","control","recovery-check","revoke","notifications"])
    parser.add_argument("--state-dir",type=Path)
    parser.add_argument("--port",type=int,default=8767)
    parser.add_argument("--renderer-image")
    parser.add_argument("--issue")
    parser.add_argument("--kind",choices=["question","answer","changes","approve"])
    parser.add_argument("--action",choices=["stop-worker","start-worker","stop"])
    args=parser.parse_args()
    if args.command=="preflight":
        print(json.dumps(preflight(args.renderer_image)))
        return
    if args.state_dir is None:
        parser.error("--state-dir is required")
    root=state_directory(args.state_dir)
    if args.command=="serve":
        serve(root,args.port,args.renderer_image)
    elif args.command=="worker":
        worker(root)
    elif args.command=="recovery-check":
        with exclusive(root),cluster(root/"database") as space:
            params=conninfo_to_dict(space.core._dsn)|{"user":"ideco_demo_admin"}
            import shutil
            pg=shutil.which("pg_dump") or "/opt/homebrew/opt/postgresql@17/bin/pg_dump"
            proof=recovery_check(params,root/"remote",root/"backups"/uuid4().hex,Path(pg).parent)
            print(json.dumps(proof))
    elif args.command=="notifications":
        from core.notifications import Notifications, Dispatcher
        from evaluation.notification_sink import LocalNotificationSink
        _,space=from_active(root)
        deliveries=Notifications(space)
        created=deliveries.enqueue()
        sink=LocalNotificationSink(root/"notification-inbox")
        dispatcher=Dispatcher(deliveries,sink)
        processed=0
        for _ in range(100):
            if not dispatcher.run_once():break
            processed+=1
        admin=PostgresPrincipalDirectory(space.app,UUID(int=1)).get_principal(UUID(int=12))
        print(json.dumps({"synthetic":True,"enqueued":created,"processed":processed,
                          "counts":deliveries.counts(admin),"inbox_messages":len(sink.messages())}))
    elif args.command=="event":
        active(root)
        if not args.issue or not args.kind:
            parser.error("--issue and --kind are required")
        item=operator_event(PersistentJira(root/"remote"),args.issue,args.kind)
        print(json.dumps({"event_id":item.id,"kind":item.kind,"synthetic":True}))
    elif args.command=="control":
        value=active(root)
        if not args.action:
            parser.error("--action is required")
        ident=uuid4().hex
        write_json(root/"control.json",{"id":ident,"instance":value["instance"],"action":args.action})
        import time
        end=time.monotonic()+60
        while time.monotonic()<end:
            if not (root/"active.json").exists():
                print(json.dumps({"action":args.action,"stopped":True}))
                return
            updated=active(root)
            if updated["last_control"]==ident:
                print(json.dumps({"action":args.action,"worker_pid":updated["worker_pid"]}))
                return
            time.sleep(0.1)
        raise ValueError("Control acknowledgement timed out")
    elif args.command in {"status","revoke"}:
        value,space=from_active(root)
        if args.command=="revoke":
            with psycopg.connect(**parameters(value,"ideco_demo_admin"),autocommit=True) as db:
                db.execute("UPDATE ideco.memberships SET active=false WHERE user_id=%s AND organization_id=%s",(UUID(int=10),UUID(int=1)))
            print(json.dumps({"synthetic_employee_revoked":True}))
        else:
            with space.core.connect() as db:
                jobs=db.execute("SELECT id,status FROM ideco.jobs ORDER BY created_at DESC LIMIT 10").fetchall()
                reviews=db.execute("SELECT id,job_id,phase,issue_id,state FROM ideco.jira_review_tasks ORDER BY created_at DESC LIMIT 20").fetchall()
            print(json.dumps({"worker_pid":value["worker_pid"],"jobs":jobs,"reviews":reviews},default=str))


if __name__=="__main__":
    try:
        main()
    except (ValueError,RuntimeError,psycopg.Error,subprocess.SubprocessError,OSError):
        raise SystemExit("Synthetic rehearsal operation failed; check local prerequisites and stand state.") from None
