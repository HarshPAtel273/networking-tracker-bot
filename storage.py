"""Keep completed networking entries on disk, scoped to their Telegram chat."""

import sqlite3
import time
from uuid import uuid4
from contextlib import closing
from pathlib import Path


class StorageError(Exception):
    """A hosted database operation failed."""


STORAGE_ERRORS = (sqlite3.Error, StorageError)

# Sentinel chat_id for global admin rows in role_users (composite PK needs a value).
ADMIN_CHAT_ID = 0


class EntryStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS entries (
                    id INTEGER PRIMARY KEY,
                    draft_id TEXT NOT NULL UNIQUE,
                    chat_id INTEGER NOT NULL,
                    author_id INTEGER NOT NULL,
                    author_name TEXT NOT NULL,
                    balak_name TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    discussion TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS entries_chat ON entries(chat_id, id)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS form_sessions (
                    id TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    author_id INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL
                )
            """)
            db.execute("CREATE TABLE IF NOT EXISTS admin_users (user_id INTEGER PRIMARY KEY)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS role_users (
                    user_id INTEGER NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('admin', 'coordinator')),
                    chat_id INTEGER NOT NULL,
                    PRIMARY KEY (user_id, role, chat_id)
                )
            """)
            for row in db.execute("SELECT user_id FROM admin_users"):
                db.execute(
                    "INSERT OR IGNORE INTO role_users(user_id, role, chat_id) VALUES (?, 'admin', ?)",
                    (row[0], ADMIN_CHAT_ID),
                )

    def create_form(self, chat_id, author_id):
        session_id = uuid4().hex
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM form_sessions WHERE expires_at < ?", (int(time.time()),))
            db.execute("INSERT INTO form_sessions VALUES (?, ?, ?, ?)",
                       (session_id, chat_id, author_id, int(time.time()) + 3600))
        return session_id

    def get_form(self, session_id, author_id):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT * FROM form_sessions WHERE id = ? AND author_id = ? AND expires_at >= ?",
                (session_id, author_id, int(time.time())),
            ).fetchone()

    def cancel_forms(self, chat_id, author_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM form_sessions WHERE author_id = ? AND chat_id = ?",
                       (author_id, chat_id))

    def cancel_form(self, session_id, author_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM form_sessions WHERE id = ? AND author_id = ?",
                       (session_id, author_id))

    def cancel_user_forms(self, author_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM form_sessions WHERE author_id = ?", (author_id,))

    def save(self, chat_id, author_id, author_name, draft):
        # A repeated attempt after a failed Telegram reply must not duplicate a note.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                INSERT INTO entries
                    (draft_id, chat_id, author_id, author_name, balak_name,
                     group_name, discussion)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(draft_id) DO NOTHING
            """, (draft["id"], chat_id, author_id, author_name,
                  draft["name"], draft["group"], draft["discussion"]))
            return db.execute(
                "SELECT id FROM entries WHERE draft_id = ?", (draft["id"],)
            ).fetchone()[0]

    def list_entries(self, chat_id, offset=0, limit=5, author_id=None):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            if author_id is None:
                return db.execute(
                    "SELECT * FROM entries WHERE chat_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                    (chat_id, limit, offset),
                ).fetchall()
            return db.execute(
                "SELECT * FROM entries WHERE chat_id = ? AND author_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (chat_id, author_id, limit, offset),
            ).fetchall()

    def list_all_entries(self, offset=0, limit=5):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT * FROM entries ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()

    def list_all_group_entries(self, limit=50000):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT * FROM entries WHERE chat_id < 0 ORDER BY chat_id, id LIMIT ?",
                (limit,),
            ).fetchall()

    def list_all_bot_entries(self, limit=50000):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT * FROM entries ORDER BY chat_id, id LIMIT ?",
                (limit,),
            ).fetchall()

    def is_admin(self, user_id):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT 1 FROM role_users WHERE user_id = ? AND role = 'admin' AND chat_id = ?",
                (user_id, ADMIN_CHAT_ID),
            ).fetchone() is not None

    def grant_admin(self, user_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO role_users(user_id, role, chat_id) VALUES (?, 'admin', ?)",
                (user_id, ADMIN_CHAT_ID),
            )
            db.execute("INSERT OR IGNORE INTO admin_users(user_id) VALUES (?)", (user_id,))

    def revoke_admin(self, user_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "DELETE FROM role_users WHERE user_id = ? AND role = 'admin'",
                (user_id,),
            )
            db.execute("DELETE FROM admin_users WHERE user_id = ?", (user_id,))

    def coordinator_chat_ids(self, user_id):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT chat_id FROM role_users WHERE user_id = ? AND role = 'coordinator'",
                    (user_id,),
                ).fetchall()
            ]

    def is_coordinator_for(self, user_id, chat_id):
        return chat_id in self.coordinator_chat_ids(user_id)

    def grant_coordinator(self, user_id, chat_id):
        if chat_id >= 0:
            raise ValueError("Coordinator chat_id must be a Telegram group.")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO role_users(user_id, role, chat_id) VALUES (?, 'coordinator', ?)",
                (user_id, chat_id),
            )

    def revoke_coordinator(self, user_id, chat_id=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if chat_id is None:
                db.execute(
                    "DELETE FROM role_users WHERE user_id = ? AND role = 'coordinator'",
                    (user_id,),
                )
            else:
                db.execute(
                    "DELETE FROM role_users WHERE user_id = ? AND role = 'coordinator' AND chat_id = ?",
                    (user_id, chat_id),
                )

    def list_roles(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            admins = [
                dict(row)
                for row in db.execute(
                    "SELECT user_id FROM role_users WHERE role = 'admin' ORDER BY user_id"
                ).fetchall()
            ]
            coordinators = [
                dict(row)
                for row in db.execute(
                    "SELECT user_id, chat_id FROM role_users WHERE role = 'coordinator' ORDER BY chat_id, user_id"
                ).fetchall()
            ]
            names = {
                row["author_id"]: row["author_name"]
                for row in db.execute(
                    """
                    SELECT author_id, author_name FROM entries
                    WHERE id IN (SELECT MAX(id) FROM entries GROUP BY author_id)
                    """
                ).fetchall()
            }
        for row in admins:
            row["author_name"] = names.get(row["user_id"])
        for row in coordinators:
            row["author_name"] = names.get(row["user_id"])
        return {"admins": admins, "coordinators": coordinators}

    def elevated_user_ids(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                row[0]
                for row in db.execute("SELECT DISTINCT user_id FROM role_users").fetchall()
            ]

    def activity_report(self):
        now = int(time.time())
        day_ago = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 86400))
        week_ago = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 7 * 86400))
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            total = db.execute("SELECT COUNT(*) AS n FROM entries").fetchone()["n"]
            today = db.execute(
                "SELECT COUNT(*) AS n FROM entries WHERE created_at >= ?", (day_ago,)
            ).fetchone()["n"]
            week = db.execute(
                "SELECT COUNT(*) AS n FROM entries WHERE created_at >= ?", (week_ago,)
            ).fetchone()["n"]
            contributors = db.execute(
                "SELECT COUNT(DISTINCT author_id) AS n FROM entries"
            ).fetchone()["n"]
            chats = db.execute(
                "SELECT COUNT(DISTINCT chat_id) AS n FROM entries"
            ).fetchone()["n"]
            open_forms = db.execute(
                "SELECT COUNT(*) AS n FROM form_sessions WHERE expires_at >= ?", (now,)
            ).fetchone()["n"]
            admins = db.execute(
                "SELECT COUNT(*) AS n FROM role_users WHERE role = 'admin'"
            ).fetchone()["n"]
            coordinators = db.execute(
                "SELECT COUNT(*) AS n FROM role_users WHERE role = 'coordinator'"
            ).fetchone()["n"]
            by_group = [
                dict(row)
                for row in db.execute(
                    "SELECT group_name, COUNT(*) AS n FROM entries GROUP BY group_name ORDER BY n DESC"
                ).fetchall()
            ]
            top_chats = [
                dict(row)
                for row in db.execute(
                    "SELECT chat_id, COUNT(*) AS n FROM entries GROUP BY chat_id ORDER BY n DESC LIMIT 5"
                ).fetchall()
            ]
            latest = db.execute(
                "SELECT created_at FROM entries ORDER BY id DESC LIMIT 1"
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
        with closing(sqlite3.connect(self.path)) as db, db:
            deleted = db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
            # sheet_deliveries may not exist in older local sqlite files
            try:
                db.execute("DELETE FROM sheet_deliveries")
            except sqlite3.Error:
                pass
            db.execute("DELETE FROM form_sessions")
            db.execute("DELETE FROM entries")
            try:
                db.execute("DELETE FROM sqlite_sequence WHERE name = 'entries'")
            except sqlite3.Error:
                pass
        return deleted
