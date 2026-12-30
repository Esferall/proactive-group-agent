"""Thread-safe SQLite storage layer for users, chat rooms, messages, media, traces, and evaluation runs."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import json
import sqlite3
import threading
import time

from .auth import generate_session_token, hash_password, verify_password
from .config import BotRuntimeConfig


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    nickname TEXT NOT NULL,
    avatar_color TEXT NOT NULL DEFAULT '#2563eb',
    role TEXT NOT NULL DEFAULT 'admin',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    last_seen_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens(user_id);

CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    bot_enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL,
    sender_type TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_nickname TEXT NOT NULL,
    avatar_color TEXT NOT NULL DEFAULT '#64748b',
    content TEXT NOT NULL DEFAULT '',
    quote_msg_id INTEGER,
    quote_preview_json TEXT NOT NULL DEFAULT '{}',
    mentions_json TEXT NOT NULL DEFAULT '[]',
    media_json TEXT NOT NULL DEFAULT '[]',
    recalled INTEGER NOT NULL DEFAULT 0,
    clear_context_marker INTEGER NOT NULL DEFAULT 0,
    topic_version INTEGER NOT NULL DEFAULT 0,
    task_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_room_time ON messages(room_id, id DESC);

CREATE TABLE IF NOT EXISTS media_assets (
    sha256 TEXT PRIMARY KEY,
    mime_type TEXT NOT NULL,
    file_path TEXT NOT NULL,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    byte_size INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    action TEXT NOT NULL,
    summary TEXT NOT NULL,
    latency_ms REAL,
    topic_version INTEGER NOT NULL DEFAULT 0,
    task_id TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traces_room_id ON traces(room_id, id DESC);

CREATE TABLE IF NOT EXISTS eval_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    config_json TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


class Database:
    """Thread-safe SQLite repository for Proactive Group Agent."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Settings ----------
    def get_kv(self, key: str) -> Optional[Any]:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM kv_settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value_json"]) if row else None

    def set_kv(self, key: str, value: Any) -> None:
        now = time.time()
        payload = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_settings(key, value_json, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, payload, now),
            )
            self._conn.commit()

    def get_bot_config(self) -> BotRuntimeConfig:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM kv_settings WHERE key = 'bot_config'").fetchone()
        if not row:
            cfg = BotRuntimeConfig()
            self.save_bot_config(cfg)
            return cfg
        return BotRuntimeConfig.from_dict(json.loads(row["value_json"]))

    def save_bot_config(self, cfg: BotRuntimeConfig) -> BotRuntimeConfig:
        now = time.time()
        payload = json.dumps(cfg.to_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_settings(key, value_json, updated_at)
                VALUES('bot_config', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (payload, now),
            )
            self._conn.commit()
        return cfg

    # ---------- Users & Auth ----------
    def count_users(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
            return int(row["c"]) if row else 0

    def create_user(
        self,
        username: str,
        password: str,
        nickname: str,
        *,
        avatar_color: str = "#2563eb",
        role: str = "admin",
    ) -> Dict[str, Any]:
        now = time.time()
        pw_hash = hash_password(password)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO users(username, password_hash, nickname, avatar_color, role, is_active, created_at, last_seen_at)
                VALUES(?, ?, ?, ?, ?, 1, ?, 0)
                """,
                (username.strip(), pw_hash, nickname.strip(), avatar_color, role, now),
            )
            self._conn.commit()
            uid = int(cur.lastrowid)
        return self.get_user_by_id(uid)  # type: ignore[return-value]

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, username, nickname, avatar_color, role, is_active, created_at, last_seen_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username = ?",
                (username.strip(),),
            ).fetchone()
        return dict(row) if row else None

    def list_users(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, username, nickname, avatar_color, role, is_active, created_at, last_seen_at FROM users ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def revoke_all_user_tokens(self, user_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
            self._conn.commit()

    def update_user(
        self,
        user_id: int,
        *,
        nickname: Optional[str] = None,
        avatar_color: Optional[str] = None,
        password: Optional[str] = None,
        is_active: Optional[bool] = None,
        keep_token: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Update user profile/credentials and revoke sessions on password change or deactivation."""
        sets: List[str] = []
        params: List[Any] = []
        revoke_sessions = False
        if nickname is not None and nickname.strip():
            sets.append("nickname = ?")
            params.append(nickname.strip()[:32])
        if avatar_color is not None and avatar_color.strip():
            sets.append("avatar_color = ?")
            params.append(avatar_color.strip()[:16])
        if password is not None and password != "":
            sets.append("password_hash = ?")
            params.append(hash_password(password))
            revoke_sessions = True
        if is_active is not None:
            sets.append("is_active = ?")
            params.append(1 if is_active else 0)
            if not is_active:
                revoke_sessions = True
        if sets:
            params.append(user_id)
            with self._lock:
                self._conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", params)
                if revoke_sessions:
                    if keep_token and (is_active is None or is_active):
                        self._conn.execute("DELETE FROM auth_tokens WHERE user_id = ? AND token != ?", (user_id, keep_token))
                    else:
                        self._conn.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
                self._conn.commit()
        return self.get_user_by_id(user_id), revoke_sessions

    def authenticate(self, username: str, password: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        row = self.get_user_by_username(username)
        if not row or not row.get("is_active"):
            return None
        uid = int(row["id"])
        verified_hash = str(row["password_hash"])
        if not verify_password(password, verified_hash):
            return None
        token, created_at, expires_at = generate_session_token()
        with self._lock:
            cur_row = self._conn.execute(
                "SELECT id, username, nickname, avatar_color, role, is_active, created_at, last_seen_at, password_hash FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
            if not cur_row or not cur_row["is_active"] or cur_row["password_hash"] != verified_hash:
                return None
            self._conn.execute("DELETE FROM auth_tokens WHERE expires_at <= ?", (created_at,))
            self._conn.execute(
                "INSERT INTO auth_tokens(token, user_id, created_at, expires_at) VALUES(?, ?, ?, ?)",
                (token, uid, created_at, expires_at),
            )
            self._conn.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (created_at, uid))
            self._conn.commit()
        user_public = {k: v for k, v in dict(cur_row).items() if k != "password_hash"}
        user_public["_token_expires_at"] = expires_at
        return token, user_public

    def verify_token(self, token: str, *, touch_last_seen: bool = True) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT u.id, u.username, u.nickname, u.avatar_color, u.role, u.is_active, u.created_at, u.last_seen_at, t.expires_at AS _token_expires_at
                FROM auth_tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token = ? AND t.expires_at > ? AND u.is_active = 1
                """,
                (token, now),
            ).fetchone()
            if row and touch_last_seen:
                self._conn.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (now, row["id"]))
                self._conn.commit()
        return dict(row) if row else None

    def revoke_token(self, token: str) -> Optional[int]:
        with self._lock:
            row = self._conn.execute("SELECT user_id FROM auth_tokens WHERE token = ?", (token,)).fetchone()
            self._conn.execute("DELETE FROM auth_tokens WHERE token = ?", (token,))
            self._conn.commit()
            return int(row["user_id"]) if row else None

    # ---------- Rooms & Messages ----------
    def ensure_room(self, room_id: str, name: str, description: str = "") -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO rooms(id, name, description, bot_enabled, created_at)
                VALUES(?, ?, ?, 1, ?)
                ON CONFLICT(id) DO NOTHING
                """,
                (room_id, name, description, now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        return dict(row)

    def list_rooms(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM rooms ORDER BY created_at ASC").fetchall()
        return [dict(r) for r in rows]

    def is_room_bot_enabled(self, room_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT bot_enabled FROM rooms WHERE id = ?", (room_id,)).fetchone()
        return bool(row["bot_enabled"]) if row else True

    def set_room_bot_enabled(self, room_id: str, enabled: bool) -> None:
        with self._lock:
            self._conn.execute("UPDATE rooms SET bot_enabled = ? WHERE id = ?", (1 if enabled else 0, room_id))
            self._conn.commit()

    def get_latest_clear_id(self, room_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS cid FROM messages WHERE room_id = ? AND clear_context_marker = 1",
                (room_id,),
            ).fetchone()
        return int(row["cid"]) if row else 0

    def get_latest_user_msg_id(self, room_id: str, *, after_id: int = 0) -> int:
        with self._lock:
            cid = self.get_latest_clear_id(room_id)
            floor = max(int(after_id), cid)
            row = self._conn.execute(
                """
                SELECT COALESCE(MAX(id), 0) AS mid
                FROM messages
                WHERE room_id = ? AND sender_type = 'user' AND recalled = 0 AND clear_context_marker = 0 AND id > ?
                """,
                (room_id, floor),
            ).fetchone()
        return int(row["mid"]) if row else 0

    def add_message(
        self,
        *,
        room_id: str,
        sender_type: str,
        sender_id: str,
        sender_nickname: str,
        avatar_color: str = "#64748b",
        content: str = "",
        quote_msg_id: Optional[int] = None,
        mentions: Optional[List[Dict[str, Any]]] = None,
        media: Optional[List[Dict[str, Any]]] = None,
        clear_context_marker: bool = False,
        topic_version: int = 0,
        task_id: str = "",
        created_at: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = created_at if created_at is not None else time.time()
        valid_quote_id: Optional[int] = None
        if quote_msg_id:
            clear_id = self.get_latest_clear_id(room_id)
            target = self.get_message(quote_msg_id)
            if (
                target
                and target["room_id"] == room_id
                and not target["clear_context_marker"]
                and not target["recalled"]
                and int(target["id"]) > clear_id
            ):
                valid_quote_id = int(target["id"])

        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO messages(
                    room_id, sender_type, sender_id, sender_nickname, avatar_color,
                    content, quote_msg_id, quote_preview_json, mentions_json, media_json,
                    recalled, clear_context_marker, topic_version, task_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    room_id,
                    sender_type,
                    sender_id,
                    sender_nickname,
                    avatar_color,
                    content,
                    valid_quote_id,
                    json.dumps(mentions or [], ensure_ascii=False),
                    json.dumps(media or [], ensure_ascii=False),
                    1 if clear_context_marker else 0,
                    topic_version,
                    task_id,
                    ts,
                ),
            )
            self._conn.commit()
            mid = int(cur.lastrowid)
        return self.get_message(mid)  # type: ignore[return-value]

    def _deserialize_message(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d.pop("quote_preview_json", None)
        recalled = bool(d["recalled"])
        d["recalled"] = recalled
        d["clear_context_marker"] = bool(d["clear_context_marker"])

        if recalled:
            d["content"] = ""
            d["mentions"] = []
            d["media"] = []
            d.pop("mentions_json", None)
            d.pop("media_json", None)
        else:
            d["mentions"] = json.loads(d.pop("mentions_json") or "[]")
            d["media"] = json.loads(d.pop("media_json") or "[]")

        qid = d.get("quote_msg_id")
        if qid and not recalled:
            qrow = self._conn.execute(
                "SELECT id, sender_id, sender_type, sender_nickname, content, media_json, recalled FROM messages WHERE id = ? AND room_id = ?",
                (qid, d["room_id"]),
            ).fetchone()
            if qrow:
                q_rec = bool(qrow["recalled"])
                if q_rec:
                    d["quote_preview"] = {
                        "id": qrow["id"],
                        "sender_id": qrow["sender_id"],
                        "sender_type": qrow["sender_type"],
                        "sender_nickname": qrow["sender_nickname"],
                        "content": "",
                        "recalled": True,
                    }
                else:
                    q_media = json.loads(qrow["media_json"] or "[]")
                    preview_txt = qrow["content"] or ("[图片]" if q_media else "")
                    d["quote_preview"] = {
                        "id": qrow["id"],
                        "sender_id": qrow["sender_id"],
                        "sender_type": qrow["sender_type"],
                        "sender_nickname": qrow["sender_nickname"],
                        "content": preview_txt[:80],
                        "recalled": False,
                    }
            else:
                d["quote_preview"] = {}
        else:
            d["quote_preview"] = {}
        return d

    def get_message(self, msg_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            return self._deserialize_message(row) if row else None

    def recall_message(self, msg_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._conn.execute("UPDATE messages SET recalled = 1 WHERE id = ?", (msg_id,))
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            return self._deserialize_message(row) if row else None

    def list_recalled_ids(self, room_id: str, limit: int = 2000) -> List[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM messages WHERE room_id = ? AND recalled = 1 ORDER BY id DESC LIMIT ?",
                (room_id, limit),
            ).fetchall()
        return [int(r["id"]) for r in rows]

    def list_messages(
        self,
        room_id: str,
        limit: int = 100,
        *,
        after_clear_only: bool = False,
        after_id: int = 0,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            if after_id > 0:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE room_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (room_id, int(after_id), limit),
                ).fetchall()
                return [self._deserialize_message(r) for r in rows]
            if after_clear_only:
                cid = self.get_latest_clear_id(room_id)
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE room_id = ? AND id > ? ORDER BY id DESC LIMIT ?",
                    (room_id, cid, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE room_id = ? ORDER BY id DESC LIMIT ?",
                    (room_id, limit),
                ).fetchall()
            return [self._deserialize_message(r) for r in reversed(rows)]

    # ---------- Media ----------
    def save_media_asset(
        self,
        *,
        sha256: str,
        mime_type: str,
        file_path: str,
        width: int,
        height: int,
        byte_size: int,
        summary: str = "",
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO media_assets(sha256, mime_type, file_path, width, height, byte_size, summary, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE media_assets.summary END
                """,
                (sha256, mime_type, file_path, width, height, byte_size, summary[:40], now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM media_assets WHERE sha256 = ?", (sha256,)).fetchone()
        return dict(row)

    def get_media_asset(self, sha256: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM media_assets WHERE sha256 = ?", (sha256,)).fetchone()
        return dict(row) if row else None

    # ---------- Traces & Eval Runs ----------
    def add_trace(
        self,
        *,
        room_id: str,
        stage: str,
        action: str,
        summary: str,
        latency_ms: Optional[float] = None,
        topic_version: int = 0,
        task_id: str = "",
        detail: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO traces(room_id, stage, action, summary, latency_ms, topic_version, task_id, detail_json, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    room_id,
                    stage,
                    action,
                    summary[:300],
                    round(latency_ms, 1) if latency_ms is not None else None,
                    topic_version,
                    task_id,
                    json.dumps(detail or {}, ensure_ascii=False),
                    now,
                ),
            )
            tid = int(cur.lastrowid)
            if tid % 200 == 0:
                self._conn.execute(
                    "DELETE FROM traces WHERE id NOT IN (SELECT id FROM traces ORDER BY id DESC LIMIT 100000)"
                )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM traces WHERE id = ?", (tid,)).fetchone()
        d = dict(row)
        d["detail"] = json.loads(d.pop("detail_json") or "{}")
        return d

    def list_traces(self, room_id: Optional[str] = None, stage: Optional[str] = None, limit: int = 80) -> List[Dict[str, Any]]:
        conds, params = [], []
        if room_id:
            conds.append("room_id = ?")
            params.append(room_id)
        if stage:
            conds.append("stage = ?")
            params.append(stage)
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM traces {where} ORDER BY id DESC LIMIT ?", params).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail_json"] or "{}")} for r in rows]

    def export_room_study_records(self, room_id: str = "main") -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Return all chronological messages and traces for study analysis."""
        with self._lock:
            m_rows = self._conn.execute(
                "SELECT * FROM messages WHERE room_id = ? ORDER BY id ASC",
                (room_id,),
            ).fetchall()
            t_rows = self._conn.execute(
                "SELECT * FROM traces WHERE room_id = ? ORDER BY id ASC",
                (room_id,),
            ).fetchall()
        msgs = [self._deserialize_message(r) for r in m_rows]
        traces = [{**dict(r), "detail": json.loads(r["detail_json"] or "{}")} for r in t_rows]
        return msgs, traces

    def clear_traces(self, room_id: Optional[str] = None) -> None:
        with self._lock:
            if room_id:
                self._conn.execute("DELETE FROM traces WHERE room_id = ?", (room_id,))
            else:
                self._conn.execute("DELETE FROM traces")
            self._conn.commit()

    def save_eval_run(self, title: str, config: Dict[str, Any], summary: Dict[str, Any], details: List[Dict[str, Any]]) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO eval_runs(title, config_json, summary_json, details_json, created_at) VALUES(?, ?, ?, ?, ?)",
                (
                    title,
                    json.dumps(config, ensure_ascii=False),
                    json.dumps(summary, ensure_ascii=False),
                    json.dumps(details, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.commit()
            eid = int(cur.lastrowid)
            row = self._conn.execute("SELECT * FROM eval_runs WHERE id = ?", (eid,)).fetchone()
        return self._deserialize_eval(row)

    @staticmethod
    def _deserialize_eval(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "config": json.loads(row["config_json"] or "{}"),
            "summary": json.loads(row["summary_json"] or "{}"),
            "details": json.loads(row["details_json"] or "[]"),
            "created_at": row["created_at"],
        }

    def list_eval_runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM eval_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._deserialize_eval(r) for r in rows]
