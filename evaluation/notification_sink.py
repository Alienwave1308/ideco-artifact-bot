"""Private persistent synthetic inbox; no addresses, bot sessions or network."""

from contextlib import closing
from hashlib import sha256
import json
from uuid import UUID
import sqlite3
from evaluation.rehearsal_remote import private_directory
from core.notifications import MESSAGES,PermanentDeliveryError

class LocalNotificationSink:
    synthetic=True
    def __init__(self,root):
        self.root=private_directory(root,'.ideco-synthetic-inbox-v1','synthetic-inbox-v1')
        self.path=self.root/'inbox.sqlite'
        if self.path.is_symlink():raise ValueError('Invalid synthetic inbox')
        self.path.touch(mode=0o600,exist_ok=True);self.path.chmod(0o600)
        with closing(sqlite3.connect(self.path,timeout=3)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS messages(key TEXT PRIMARY KEY,body TEXT NOT NULL,receipt TEXT NOT NULL)');db.commit()

    async def send(self,message,key):
        if (set(message)!={'event_id','kind','record_id','text'} or message['kind'] not in MESSAGES
            or message['text']!=MESSAGES[message['kind']] or len(key)>100):
            raise PermanentDeliveryError('Invalid synthetic message')
        UUID(message['event_id']);UUID(message['record_id'])
        body=json.dumps(message,sort_keys=True)
        with closing(sqlite3.connect(self.path,timeout=3)) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                old=db.execute('SELECT body,receipt FROM messages WHERE key=?',(key,)).fetchone()
                if old:
                    if old[0]!=body:raise PermanentDeliveryError('Conflicting delivery key')
                    return old[1]
                if db.execute('SELECT count(*) FROM messages').fetchone()[0]>=10000:
                    raise PermanentDeliveryError('Synthetic inbox quota reached')
                receipt=sha256(key.encode()).hexdigest()
                db.execute('INSERT INTO messages VALUES(?,?,?)',(key,body,receipt))
                return receipt

    def messages(self):
        with closing(sqlite3.connect(self.path,timeout=3)) as db:
            return [json.loads(r[0]) for r in db.execute('SELECT body FROM messages ORDER BY key')]
