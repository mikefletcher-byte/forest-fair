"""Durable web-chat state; writers serialize with SQLite transactions."""

import hashlib
import secrets
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


class ChatError(Exception):
    def __init__(self, code, status=409, retry_after=None):
        super().__init__(code)
        self.code, self.status, self.retry_after = code, status, retry_after


class WebChatStore:
    def __init__(self, auth_store, *, guest_days=7, account_days=90, message_limit=500):
        self.auth_store = auth_store
        self.guest_ttl = guest_days * 86400
        self.account_ttl = account_days * 86400
        self.message_limit = message_limit

    def initialize(self):
        script = Path(__file__).with_name('web_chat_schema.sql').read_text(encoding='utf-8')
        with self.auth_store._connect() as db:
            db.executescript(script)

    @contextmanager
    def write(self):
        with self.auth_store._connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def token_hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def lookup(self, db, user_id, token):
        if user_id is not None:
            return db.execute('SELECT * FROM web_chat_threads WHERE user_id = ? AND expires_at > ?',
                              (user_id, int(time.time()))).fetchone()
        if token:
            return db.execute('SELECT * FROM web_chat_threads WHERE guest_hash = ? AND expires_at > ?',
                              (self.token_hash(token), int(time.time()))).fetchone()
        return None

    def owned(self, db, thread_id, user_id, token):
        thread = self.lookup(db, user_id, token)
        if thread is None or thread['id'] != thread_id:
            raise ChatError('chat_not_found', 404)
        return thread

    @staticmethod
    def public(thread):
        return {key: thread[key] for key in ('id', 'mode', 'notice', 'expires_at')}

    def session(self, user_id, token, guest_scope):
        with self.write() as db:
            thread = self.lookup(db, user_id, token)
            if thread:
                return self.public(thread), None
            now = int(time.time())
            if user_id is not None:
                db.execute('DELETE FROM web_chat_threads WHERE user_id = ? AND expires_at <= ?', (user_id, now))
            else:
                self.consume(db, guest_scope, 5, 3600, now)
            token = secrets.token_urlsafe(32) if user_id is None else None
            thread_id = uuid4().hex
            db.execute('INSERT INTO web_chat_threads (id,user_id,guest_hash,updated_at,expires_at) VALUES (?,?,?,?,?)',
                       (thread_id, user_id, self.token_hash(token) if token else None, now,
                        now + (self.guest_ttl if token else self.account_ttl)))
            return self.public(self.lookup(db, user_id, token)), token

    def touch(self, db, thread):
        now = int(time.time())
        expiry = thread['expires_at'] if thread['user_id'] is None else now + self.account_ttl
        db.execute('UPDATE web_chat_threads SET updated_at=?, expires_at=? WHERE id=?', (now, expiry, thread['id']))

    def migrate_guest(self, user_id, token):
        with self.write() as db:
            guest = self.lookup(db, None, token)
            if not guest:
                raise ChatError('guest_chat_not_found', 404)
            account = self.lookup(db, user_id, None)
            if account is None:
                db.execute('DELETE FROM web_chat_threads WHERE user_id=? AND expires_at <= ?', (user_id, int(time.time())))
            for thread in (guest, account):
                if thread and (thread['mode'] in ('pending', 'active') or self.processing(db, thread['id'])):
                    raise ChatError('chat_busy')
            expiry = int(time.time()) + self.account_ttl
            if account:
                if self.count(db, guest['id']) + self.count(db, account['id']) > self.message_limit:
                    raise ChatError('history_full')
                # Preserve both histories even if two clients reused the same request ID.
                db.execute('''UPDATE web_chat_messages SET client_id=NULL WHERE thread_id=? AND client_id IN
                              (SELECT client_id FROM web_chat_messages WHERE thread_id=?)''', (guest['id'], account['id']))
                db.execute('UPDATE web_chat_messages SET thread_id=? WHERE thread_id=?', (account['id'], guest['id']))
                db.execute('DELETE FROM web_chat_threads WHERE id=?', (guest['id'],))
                self.touch(db, account)
            else:
                db.execute('UPDATE web_chat_threads SET user_id=?, guest_hash=NULL, expires_at=? WHERE id=?',
                           (user_id, expiry, guest['id']))
            return self.public(self.lookup(db, user_id, None))

    @staticmethod
    def consume(db, scope, limit, interval, now):
        bucket = now // interval
        end = (bucket + 1) * interval
        changed = db.execute('''INSERT INTO web_chat_limits (scope,bucket,expires_at,count) VALUES (?,?,?,1)
                                ON CONFLICT(scope,bucket) DO UPDATE SET count=count+1 WHERE count < ?''',
                             (scope, bucket, end, limit)).rowcount
        if not changed:
            raise ChatError('rate_limited', 429, end - now)

    def debit(self, scopes):
        with self.write() as db:
            now = int(time.time())
            for scope, limit, interval in scopes:
                self.consume(db, scope, limit, interval, now)

    def debit_generation(self, thread_id, buyer_id, limit):
        with self.write() as db:
            now = int(time.time())
            current = db.execute('''SELECT 1 FROM web_chat_messages m JOIN web_chat_threads t ON t.id=m.thread_id
                                    WHERE m.id=? AND t.id=? AND m.status='processing' AND t.expires_at>?
                                    AND t.mode IN ('ai','closed')''', (buyer_id, thread_id, now)).fetchone()
            if not current:
                raise ChatError('generation_cancelled')
            self.consume(db, 'gemini:utc', limit, 86400, now)

    @staticmethod
    def count(db, thread_id):
        return db.execute('SELECT count(*) FROM web_chat_messages WHERE thread_id=?', (thread_id,)).fetchone()[0]

    @staticmethod
    def processing(db, thread_id):
        return db.execute("SELECT 1 FROM web_chat_messages WHERE thread_id=? AND status='processing'",
                          (thread_id,)).fetchone()

    @staticmethod
    def insert(db, thread_id, role, text, client_id=None, status='done'):
        cursor = db.execute('INSERT INTO web_chat_messages(thread_id,role,text,client_id,created_at,status) VALUES (?,?,?,?,?,?)',
                            (thread_id, role, text, client_id, int(time.time()), status))
        return dict(db.execute('SELECT id,role,text,created_at,status,client_id FROM web_chat_messages WHERE id=?',
                               (cursor.lastrowid,)).fetchone())

    def add_buyer(self, thread_id, user_id, token, client_id, text, *, handoff, ai_slot, scopes):
        with self.write() as db:
            thread = self.owned(db, thread_id, user_id, token)
            existing = db.execute('SELECT id,role,text,created_at,status,client_id FROM web_chat_messages WHERE thread_id=? AND client_id=?',
                                  (thread_id, client_id)).fetchone()
            if existing:
                if existing['text'] != text:
                    raise ChatError('request_id_conflict')
                return dict(existing), 'duplicate'
            if self.count(db, thread_id) >= self.message_limit - 3:
                raise ChatError('history_full')
            mode = thread['mode']
            if mode not in ('pending', 'active') and not handoff:
                if self.processing(db, thread_id):
                    raise ChatError('message_processing', 409, 2)
                if not ai_slot:
                    raise ChatError('generation_busy', 429, 3)
                if mode == 'closed':
                    db.execute("UPDATE web_chat_threads SET mode='ai' WHERE id=?", (thread_id,))
                status, action = 'processing', 'generate'
            else:
                status, action = 'done', 'manager'
            for scope, limit, interval in scopes:
                self.consume(db, scope, limit, interval, int(time.time()))
            row = self.insert(db, thread_id, 'buyer', text, client_id, status)
            if handoff and mode not in ('pending', 'active'):
                self.begin_manager(db, thread_id)
                action = 'notify:' + db.execute('SELECT case_id FROM web_chat_cases WHERE thread_id=?', (thread_id,)).fetchone()[0]
            self.touch(db, thread)
            return row, action

    @staticmethod
    def begin_manager(db, thread_id):
        db.execute('INSERT OR REPLACE INTO web_chat_cases(thread_id,case_id) VALUES (?,?)', (thread_id, uuid4().hex))
        db.execute("UPDATE web_chat_threads SET mode='pending', manager_id=NULL, notice='sending' WHERE id=?", (thread_id,))
        db.execute("UPDATE web_chat_messages SET status='cancelled' WHERE thread_id=? AND status='processing'", (thread_id,))

    def request_manager(self, thread_id, user_id, token, scope):
        with self.write() as db:
            thread = self.owned(db, thread_id, user_id, token)
            if thread['mode'] == 'active' or (thread['mode'] == 'pending' and thread['notice'] != 'failed'):
                return None
            self.consume(db, scope, 3, 300, int(time.time()))
            self.begin_manager(db, thread_id)
            self.touch(db, thread)
            return db.execute('SELECT case_id FROM web_chat_cases WHERE thread_id=?', (thread_id,)).fetchone()[0]

    def case_id(self, thread_id):
        with self.auth_store._connect() as db:
            row = db.execute('SELECT case_id FROM web_chat_cases WHERE thread_id=?', (thread_id,)).fetchone()
            return row[0] if row else None

    def record_notice(self, thread_id, case_id, manager_id, message_id):
        with self.write() as db:
            db.execute('INSERT OR IGNORE INTO web_chat_telegram_messages VALUES (?,?,?,?)',
                       (manager_id, message_id, thread_id, case_id))

    def reply_target(self, manager_id, message_id):
        with self.auth_store._connect() as db:
            row = db.execute('SELECT thread_id,case_id FROM web_chat_telegram_messages WHERE manager_id=? AND message_id=?',
                             (manager_id, message_id)).fetchone()
            return tuple(row) if row else None

    def cancel_manager(self, thread_id, user_id, token):
        with self.write() as db:
            thread = self.owned(db, thread_id, user_id, token)
            if thread['mode'] == 'active':
                raise ChatError('manager_already_connected')
            if thread['mode'] == 'pending':
                db.execute("UPDATE web_chat_threads SET mode='ai',manager_id=NULL,notice=NULL WHERE id=?", (thread_id,))
                db.execute('DELETE FROM web_chat_cases WHERE thread_id=?', (thread_id,))
                self.insert(db, thread_id, 'system', 'Ожидание менеджера отменено. Консультацию ведёт ИИ.')
                self.touch(db, thread)

    def notice_result(self, thread_id, sent, case_id=None):
        with self.write() as db:
            db.execute("UPDATE web_chat_threads SET notice=? WHERE id=? AND mode='pending' AND notice='sending' AND (? IS NULL OR EXISTS (SELECT 1 FROM web_chat_cases WHERE thread_id=? AND case_id=?))",
                       ('sent' if sent else 'failed', thread_id, case_id, thread_id, case_id))

    def finish_turn(self, thread_id, buyer_id, reply, status):
        with self.write() as db:
            updated = db.execute('''UPDATE web_chat_messages SET status=? WHERE id=? AND thread_id=? AND status='processing'
                                    AND EXISTS (SELECT 1 FROM web_chat_threads WHERE id=? AND mode IN ('ai','closed') AND expires_at > ?)''',
                                 (status, buyer_id, thread_id, thread_id, int(time.time()))).rowcount
            if updated and reply:
                self.insert(db, thread_id, 'ai', reply)

    def context(self, thread_id, before=None, limit=24):
        with self.auth_store._connect() as db:
            return list(reversed(db.execute('''SELECT role,text,status FROM web_chat_messages WHERE thread_id=?
                    AND (? IS NULL OR id < ?) AND status='done' AND role!='system' ORDER BY id DESC LIMIT ?''',
                                            (thread_id, before, before, limit)).fetchall()))

    def page(self, thread_id, user_id, token, *, before=None, after=None, limit=30):
        with self.auth_store._connect() as db:
            db.execute('BEGIN')
            thread = self.owned(db, thread_id, user_id, token)
            select = 'SELECT id,role,text,created_at,status,client_id FROM web_chat_messages WHERE thread_id=? '
            if after is not None:
                rows = db.execute(select + 'AND id > ? ORDER BY id LIMIT ?', (thread_id, after, limit + 1)).fetchall()
                page = rows[:limit]
            else:
                rows = db.execute(select + 'AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?',
                                  (thread_id, before, before, limit + 1)).fetchall()
                page = list(reversed(rows[:limit]))
            latest = db.execute("SELECT id,status FROM web_chat_messages WHERE thread_id=? AND role='buyer' ORDER BY id DESC LIMIT 1",
                                (thread_id,)).fetchone()
            state = {**self.public(thread), 'latest_buyer': dict(latest) if latest else None}
            return state, [dict(row) for row in page], len(rows) > limit

    def manager_action(self, thread_id, manager_id, action, text=None, *, source_id=None, case_id=None):
        with self.write() as db:
            thread = db.execute('SELECT * FROM web_chat_threads WHERE id=? AND expires_at > ?',
                                (thread_id, int(time.time()))).fetchone()
            if not thread or thread['mode'] not in ('pending', 'active'):
                raise ChatError('manager_request_not_found', 404)
            if case_id is not None and not db.execute('SELECT 1 FROM web_chat_cases WHERE thread_id=? AND case_id=?',
                                                      (thread_id, case_id)).fetchone():
                raise ChatError('manager_request_not_found', 404)
            if action == 'read' and (thread['mode'] == 'pending' or thread['manager_id'] == manager_id):
                return
            if action == 'accept' and thread['mode'] == 'pending':
                db.execute("UPDATE web_chat_threads SET mode='active',manager_id=?,notice='sent' WHERE id=?", (manager_id, thread_id))
                self.insert(db, thread_id, 'system', 'Менеджер подключился к диалогу.')
            elif thread['mode'] != 'active' or thread['manager_id'] != manager_id:
                raise ChatError('manager_not_assigned', 403)
            elif action == 'reply':
                if source_id and db.execute('SELECT 1 FROM web_chat_messages WHERE thread_id=? AND client_id=?',
                                            (thread_id, source_id)).fetchone():
                    return
                if self.count(db, thread_id) >= self.message_limit - 1:
                    raise ChatError('history_full')
                self.insert(db, thread_id, 'manager', text, source_id)
            elif action == 'close':
                db.execute("UPDATE web_chat_threads SET mode='closed',manager_id=NULL,notice=NULL WHERE id=?", (thread_id,))
                self.insert(db, thread_id, 'system', 'Менеджер завершил обращение. Консультацию снова ведёт ИИ.')
            self.touch(db, thread)

    def clear(self, thread_id, user_id, token):
        with self.write() as db:
            self.owned(db, thread_id, user_id, token)
            db.execute('DELETE FROM web_chat_threads WHERE id=?', (thread_id,))

    def cleanup(self, *, recovering=False):
        with self.write() as db:
            now = int(time.time())
            db.execute('DELETE FROM web_chat_threads WHERE expires_at <= ?', (now,))
            db.execute('DELETE FROM web_chat_limits WHERE expires_at <= ?', (now,))
            if recovering:
                db.execute("UPDATE web_chat_messages SET status='failed' WHERE status='processing'")
                db.execute("UPDATE web_chat_threads SET notice='failed' WHERE notice='sending'")
