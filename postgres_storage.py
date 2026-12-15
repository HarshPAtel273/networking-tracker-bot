"""Shared, durable networking storage for Vercel webhook instances."""

from contextlib import contextmanager
import time
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from storage import ADMIN_CHAT_ID, StorageError

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id BIGSERIAL PRIMARY KEY,
    draft_id TEXT NOT NULL UNIQUE,
    chat_id BIGINT NOT NULL,
    author_id BIGINT NOT NULL,
    author_name TEXT NOT NULL,
    balak_name TEXT NOT NULL,
    group_name TEXT NOT NULL,
    discussion TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS entries_chat ON entries(chat_id, id);
CREATE TABLE IF NOT EXISTS form_sessions (
    id TEXT PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    author_id BIGINT NOT NULL,
    expires_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS sheet_deliveries (
    entry_id BIGINT PRIMARY KEY REFERENCES entries(id),
    state TEXT NOT NULL CHECK (state IN ('in_flight', 'sent', 'needs_review')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS admin_users (
    user_id BIGINT PRIMARY KEY,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS role_users (
    user_id BIGINT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'coordinator')),
    chat_id BIGINT NOT NULL,
    PRIMARY KEY (user_id, role, chat_id)
);
"""


class PostgresStore:
    def __init__(self, url):
        if not url:
            raise StorageError("DATABASE_URL is missing.")
        self.url = url

    @contextmanager
    def connect(self):
        try:
            with psycopg.connect(self.url, row_factory=dict_row, connect_timeout=10,
                                sslmode="require", prepare_threshold=None) as db:
                yield db
        except psycopg.Error:
            # Connection errors may contain credentials, so keep them out of logs.
            raise StorageError("Hosted database operation failed.") from None

    def initialize(self):
        with self.connect() as db:
            db.execute(SCHEMA)
            db.execute("""
                INSERT INTO role_users (user_id, role, chat_id)
                SELECT user_id, 'admin', %s FROM admin_users
                ON CONFLICT DO NOTHING
            """, (ADMIN_CHAT_ID,))

    def check(self):
        with self.connect() as db:
            db.execute("SELECT id FROM entries LIMIT 0")
            db.execute("SELECT id FROM form_sessions LIMIT 0")
            db.execute("SELECT user_id FROM role_users LIMIT 0")
            db.execute("SELECT entry_id FROM sheet_deliveries LIMIT 0")

    def create_form(self, chat_id, author_id):
        session_id = uuid4().hex
        with self.connect() as db:
            db.execute("DELETE FROM form_sessions WHERE expires_at < %s", (int(time.time()),))
            db.execute("INSERT INTO form_sessions VALUES (%s, %s, %s, %s)",
                       (session_id, chat_id, author_id, int(time.time()) + 3600))
        return session_id

    def get_form(self, session_id, author_id):
        with self.connect() as db:
            return db.execute(
                "SELECT * FROM form_sessions WHERE id = %s AND author_id = %s AND expires_at >= %s",
                (session_id, author_id, int(time.time())),
            ).fetchone()

    def cancel_forms(self, chat_id, author_id):
        with self.connect() as db:
            db.execute("DELETE FROM form_sessions WHERE author_id = %s AND chat_id = %s",
                       (author_id, chat_id))

    def cancel_form(self, session_id, author_id):
        with self.connect() as db:
            db.execute("DELETE FROM form_sessions WHERE id = %s AND author_id = %s",
                       (session_id, author_id))

    def cancel_user_forms(self, author_id):
        with self.connect() as db:
            db.execute("DELETE FROM form_sessions WHERE author_id = %s", (author_id,))

    def save(self, chat_id, author_id, author_name, draft):
        with self.connect() as db:
            db.execute("""
                INSERT INTO entries
                    (draft_id, chat_id, author_id, author_name, balak_name, group_name, discussion)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(draft_id) DO NOTHING
            """, (draft["id"], chat_id, author_id, author_name,
                  draft["name"], draft["group"], draft["discussion"]))
            return db.execute("SELECT id FROM entries WHERE draft_id = %s",
                              (draft["id"],)).fetchone()["id"]

    def list_entries(self, chat_id, offset=0, limit=5, author_id=None):
        with self.connect() as db:
            author_filter = "" if author_id is None else " AND author_id = %s"
            params = (chat_id, limit, offset) if author_id is None else (chat_id, author_id, limit, offset)
            return db.execute("""
                SELECT id, draft_id, chat_id, author_id, author_name, balak_name,
                       group_name, discussion,
                       to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS created_at
                FROM entries WHERE chat_id = %s""" + author_filter + " ORDER BY id DESC LIMIT %s OFFSET %s", params).fetchall()

    def list_all_entries(self, offset=0, limit=5):
        with self.connect() as db:
            return db.execute("""
                SELECT id, draft_id, chat_id, author_id, author_name, balak_name,
                       group_name, discussion,
                       to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS created_at
                FROM entries ORDER BY id DESC LIMIT %s OFFSET %s
            """, (limit, offset)).fetchall()

    def list_all_group_entries(self, limit=50000):
        with self.connect() as db:
            return db.execute("""
                SELECT id, chat_id, author_id, author_name, balak_name, group_name,
                       discussion, to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS created_at
                FROM entries WHERE chat_id < 0 ORDER BY chat_id, id LIMIT %s
            """, (limit,)).fetchall()

    def list_all_bot_entries(self, limit=50000):
        with self.connect() as db:
            return db.execute("""
                SELECT id, chat_id, author_id, author_name, balak_name, group_name,
                       discussion, to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS created_at
                FROM entries ORDER BY chat_id, id LIMIT %s
            """, (limit,)).fetchall()

    def is_admin(self, user_id):
        with self.connect() as db:
            return db.execute(
                "SELECT 1 FROM role_users WHERE user_id = %s AND role = 'admin' AND chat_id = %s",
                (user_id, ADMIN_CHAT_ID),
            ).fetchone() is not None

    def grant_admin(self, user_id):
        with self.connect() as db:
            db.execute(
                "INSERT INTO role_users(user_id, role, chat_id) VALUES (%s, 'admin', %s) ON CONFLICT DO NOTHING",
                (user_id, ADMIN_CHAT_ID),
            )
            db.execute(
                "INSERT INTO admin_users(user_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (user_id,),
            )

    def revoke_admin(self, user_id):
        with self.connect() as db:
            db.execute(
                "DELETE FROM role_users WHERE user_id = %s AND role = 'admin'",
                (user_id,),
            )
            db.execute("DELETE FROM admin_users WHERE user_id = %s", (user_id,))

    def coordinator_chat_ids(self, user_id):
        with self.connect() as db:
            return [
                row["chat_id"]
                for row in db.execute(
                    "SELECT chat_id FROM role_users WHERE user_id = %s AND role = 'coordinator'",
                    (user_id,),
                ).fetchall()
            ]

    def is_coordinator_for(self, user_id, chat_id):
        return chat_id in self.coordinator_chat_ids(user_id)

    def grant_coordinator(self, user_id, chat_id):
        if chat_id >= 0:
            raise ValueError("Coordinator chat_id must be a Telegram group.")
        with self.connect() as db:
            db.execute(
                "INSERT INTO role_users(user_id, role, chat_id) VALUES (%s, 'coordinator', %s) ON CONFLICT DO NOTHING",
                (user_id, chat_id),
            )

    def revoke_coordinator(self, user_id, chat_id=None):
        with self.connect() as db:
            if chat_id is None:
                db.execute(
                    "DELETE FROM role_users WHERE user_id = %s AND role = 'coordinator'",
                    (user_id,),
                )
            else:
                db.execute(
                    "DELETE FROM role_users WHERE user_id = %s AND role = 'coordinator' AND chat_id = %s",
                    (user_id, chat_id),
                )

    def list_roles(self):
        with self.connect() as db:
            admins = db.execute(
                "SELECT user_id FROM role_users WHERE role = 'admin' ORDER BY user_id"
            ).fetchall()
            coordinators = db.execute(
                "SELECT user_id, chat_id FROM role_users WHERE role = 'coordinator' ORDER BY chat_id, user_id"
            ).fetchall()
            name_rows = db.execute("""
                SELECT DISTINCT ON (author_id) author_id, author_name
                FROM entries ORDER BY author_id, id DESC
            """).fetchall()
        names = {row["author_id"]: row["author_name"] for row in name_rows}
        for row in admins:
            row["author_name"] = names.get(row["user_id"])
        for row in coordinators:
            row["author_name"] = names.get(row["user_id"])
        return {"admins": admins, "coordinators": coordinators}

    def elevated_user_ids(self):
        with self.connect() as db:
            return [
                row["user_id"]
                for row in db.execute("SELECT DISTINCT user_id FROM role_users").fetchall()
            ]

    def activity_report(self):
        with self.connect() as db:
            total = db.execute("SELECT COUNT(*) AS n FROM entries").fetchone()["n"]
            today = db.execute(
                "SELECT COUNT(*) AS n FROM entries WHERE created_at >= NOW() - INTERVAL '1 day'"
            ).fetchone()["n"]
            week = db.execute(
                "SELECT COUNT(*) AS n FROM entries WHERE created_at >= NOW() - INTERVAL '7 days'"
            ).fetchone()["n"]
            contributors = db.execute(
                "SELECT COUNT(DISTINCT author_id) AS n FROM entries"
            ).fetchone()["n"]
            chats = db.execute(
                "SELECT COUNT(DISTINCT chat_id) AS n FROM entries"
            ).fetchone()["n"]
            open_forms = db.execute(
                "SELECT COUNT(*) AS n FROM form_sessions WHERE expires_at >= %s",
                (int(time.time()),),
            ).fetchone()["n"]
            admins = db.execute(
                "SELECT COUNT(*) AS n FROM role_users WHERE role = 'admin'"
            ).fetchone()["n"]
            coordinators = db.execute(
                "SELECT COUNT(*) AS n FROM role_users WHERE role = 'coordinator'"
            ).fetchone()["n"]
            by_group = db.execute(
                "SELECT group_name, COUNT(*) AS n FROM entries GROUP BY group_name ORDER BY n DESC"
            ).fetchall()
            top_chats = db.execute(
                "SELECT chat_id, COUNT(*) AS n FROM entries GROUP BY chat_id ORDER BY n DESC LIMIT 5"
            ).fetchall()
            latest = db.execute(
                "SELECT to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS created_at "
                "FROM entries ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "total": total,
            "today": today,
            "week": week,
            "contributors": contributors,
            "chats": chats,
            "open_forms": open_forms,
            "admins": admins,
            "coordinators": coordinators,
            "by_group": by_group,
            "top_chats": top_chats,
            "latest": latest["created_at"] if latest else None,
        }

    def sanitize_entries(self):
        """Delete all networking entries and related form/sheet rows. Roles are kept."""
        with self.connect() as db:
            deleted = db.execute("SELECT COUNT(*) AS n FROM entries").fetchone()["n"]
            db.execute("DELETE FROM sheet_deliveries")
            db.execute("DELETE FROM form_sessions")
            db.execute("DELETE FROM entries")
        return deleted

    def claim_sheet_entry(self, entry_id, chat_id):
        """One durable claim per entry, across workers and Telegram redelivery."""
        with self.connect() as db:
            entry = db.execute("SELECT * FROM entries WHERE id = %s AND chat_id = %s",
                               (entry_id, chat_id)).fetchone()
            if not entry:
                raise StorageError("No matching entry in the selected chat.")
            inserted = db.execute("""
                INSERT INTO sheet_deliveries (entry_id, state) VALUES (%s, 'in_flight')
                ON CONFLICT(entry_id) DO NOTHING RETURNING entry_id
            """, (entry_id,)).fetchone()
            if inserted:
                return {"state": "claimed", "entry": entry}
            state = db.execute("SELECT state FROM sheet_deliveries WHERE entry_id = %s",
                               (entry_id,)).fetchone()["state"]
            return {"state": state}

    def finish_sheet_entry(self, entry_id, state):
        if state not in ("sent", "needs_review"):
            raise ValueError("Invalid sheet delivery state.")
        with self.connect() as db:
            db.execute("""
                UPDATE sheet_deliveries SET state = %s, updated_at = CURRENT_TIMESTAMP
                WHERE entry_id = %s AND state = 'in_flight'
            """, (state, entry_id))
