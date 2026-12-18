"""极简 sqlite 存储。

archive 是"被管理的账号"权威表（Emby 自身没有到期字段，只能外部记）；
accounts 只负责 Telegram 绑定关系，解绑不影响归档记录。
"""

import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    tg_id      INTEGER PRIMARY KEY,
    emby_id    TEXT NOT NULL,
    username   TEXT NOT NULL,
    expire_at  INTEGER,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS archive (
    emby_id    TEXT PRIMARY KEY,
    username   TEXT NOT NULL,
    expire_at  INTEGER,
    disabled   INTEGER NOT NULL DEFAULT 0
);
"""


def _conn(path: str) -> sqlite3.Connection:
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    return c


def init(path: str):
    with _conn(path) as c:
        c.executescript(SCHEMA)


def bind(path: str, tg_id: int, emby_id: str, username: str, expire_at: int | None = None):
    with _conn(path) as c:
        row = c.execute("SELECT expire_at FROM archive WHERE emby_id=?", (emby_id,)).fetchone()
        keep = row["expire_at"] if row and expire_at is None else expire_at
        c.execute(
            "INSERT INTO accounts(tg_id, emby_id, username, expire_at, created_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(tg_id) DO UPDATE SET "
            "emby_id=excluded.emby_id, username=excluded.username, expire_at=excluded.expire_at",
            (tg_id, emby_id, username, keep, int(time.time())),
        )


def unbind(path: str, tg_id: int):
    with _conn(path) as c:
        c.execute("DELETE FROM accounts WHERE tg_id=?", (tg_id,))


def by_tg(path: str, tg_id: int):
    with _conn(path) as c:
        return c.execute("SELECT * FROM accounts WHERE tg_id=?", (tg_id,)).fetchone()


def set_expire(path: str, emby_id: str, username: str, expire_at: int):
    """无论是否已绑定 TG，都写进 archive，保证 /new 出来的号也能被到期扫描覆盖。"""
    with _conn(path) as c:
        c.execute("UPDATE accounts SET expire_at=? WHERE emby_id=?", (expire_at, emby_id))
        c.execute(
            "INSERT INTO archive(emby_id, username, expire_at, disabled) VALUES(?,?,?,0) "
            "ON CONFLICT(emby_id) DO UPDATE SET username=excluded.username, "
            "expire_at=excluded.expire_at, disabled=0",
            (emby_id, username, expire_at),
        )


def all_accounts(path: str):
    with _conn(path) as c:
        return c.execute(
            "SELECT * FROM archive ORDER BY COALESCE(NULLIF(expire_at,0), 9999999999)"
        ).fetchall()


def due(path: str, now_ts: int):
    with _conn(path) as c:
        return c.execute(
            "SELECT * FROM archive WHERE disabled=0 AND expire_at IS NOT NULL "
            "AND expire_at>0 AND expire_at<=?",
            (now_ts,),
        ).fetchall()


def mark_disabled(path: str, emby_id: str):
    with _conn(path) as c:
        c.execute("UPDATE archive SET disabled=1, expire_at=0 WHERE emby_id=?", (emby_id,))
        c.execute("UPDATE accounts SET expire_at=0 WHERE emby_id=?", (emby_id,))


# ---------------- 弱密码绑定宽限 ----------------

SCHEMA += """
CREATE TABLE IF NOT EXISTS weak_pw_guard (
    emby_id     TEXT PRIMARY KEY,
    tg_id       INTEGER,
    username    TEXT,
    detected_at INTEGER NOT NULL,
    dead_at     INTEGER NOT NULL,
    status      TEXT DEFAULT 'pending',
    reminded_at INTEGER,
    banned_at   INTEGER
);
"""


def record_weak(path: str, tg_id: int, emby_id: str, username: str, days: int = 3) -> int:
    """记下弱密码绑定，返回截止时间戳。已有 pending 记录保留原截止时间。"""
    now = int(time.time())
    with _conn(path) as c:
        row = c.execute("SELECT * FROM weak_pw_guard WHERE emby_id=?", (emby_id,)).fetchone()
        if row and row["status"] == "pending":
            c.execute(
                "UPDATE weak_pw_guard SET tg_id=?, username=? WHERE emby_id=?",
                (tg_id, username, emby_id),
            )
            return int(row["dead_at"])
        dead = now + max(1, int(days)) * 86400
        c.execute(
            "INSERT INTO weak_pw_guard(emby_id, tg_id, username, detected_at, dead_at, status, reminded_at, banned_at) "
            "VALUES(?,?,?,?,?,'pending',?,0) "
            "ON CONFLICT(emby_id) DO UPDATE SET tg_id=excluded.tg_id, username=excluded.username, "
            "detected_at=excluded.detected_at, dead_at=excluded.dead_at, status='pending', "
            "reminded_at=excluded.reminded_at, banned_at=0",
            (emby_id, tg_id, username, now, dead, now),
        )
        return dead


def clear_weak(path: str, emby_id: str) -> bool:
    with _conn(path) as c:
        row = c.execute("SELECT status FROM weak_pw_guard WHERE emby_id=?", (emby_id,)).fetchone()
        if not row or row["status"] not in ("pending", "banned"):
            return False
        c.execute("UPDATE weak_pw_guard SET status='cleared' WHERE emby_id=?", (emby_id,))
        return True


def weak_by_emby(path: str, emby_id: str):
    with _conn(path) as c:
        return c.execute("SELECT * FROM weak_pw_guard WHERE emby_id=?", (emby_id,)).fetchone()


def pending_weak(path: str):
    with _conn(path) as c:
        return c.execute("SELECT * FROM weak_pw_guard WHERE status='pending'").fetchall()


def mark_weak(path: str, emby_id: str, status: str):
    with _conn(path) as c:
        c.execute(
            "UPDATE weak_pw_guard SET status=?, banned_at=? WHERE emby_id=?",
            (status, int(time.time()) if status == "banned" else 0, emby_id),
        )
