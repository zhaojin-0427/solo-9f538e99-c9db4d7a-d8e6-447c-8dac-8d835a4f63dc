"""SQLite 持久层：所有现场状态（闸室、船只、方案、闸次、回报）都落库，
服务重启后可直接查询在办闸次并续办。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

LOCK = threading.RLock()

_PATH = os.environ.get("LOCK_DB_PATH", "lock.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chambers (
  id           TEXT PRIMARY KEY,
  level        TEXT NOT NULL CHECK (level IN ('up','down')),
  length_limit REAL NOT NULL,
  single_cost  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS config (
  key   TEXT PRIMARY KEY,
  value REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ships (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  ship_id TEXT NOT NULL,
  side    TEXT NOT NULL CHECK (side IN ('up','down')),
  seq     INTEGER NOT NULL,
  length  REAL NOT NULL,
  status  TEXT NOT NULL DEFAULT 'waiting'
          CHECK (status IN ('waiting','passed','withdrawn'))
);
CREATE TABLE IF NOT EXISTS plans (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  status      TEXT NOT NULL CHECK (status IN ('active','done')),
  total_water REAL NOT NULL,
  current_no  INTEGER NOT NULL DEFAULT 1,
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lockages (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  plan_id     INTEGER NOT NULL REFERENCES plans(id),
  no          INTEGER NOT NULL,
  mode        TEXT NOT NULL CHECK (mode IN ('single','combined')),
  cost        REAL NOT NULL,
  ops         TEXT NOT NULL,       -- JSON: [{"chamber","side","ships":[...]}]
  -- 办结标记：移船/切水位/推进与回报在同一事务内写入。
  -- 为空且各室已报齐 = 中断遗留的「待办结」闸次。
  executed_at TEXT,
  UNIQUE (plan_id, no)
);
CREATE TABLE IF NOT EXISTS reports (
  lockage_id  INTEGER NOT NULL REFERENCES lockages(id),
  chamber_id  TEXT NOT NULL,
  reported_at TEXT NOT NULL,
  PRIMARY KEY (lockage_id, chamber_id)
);
"""


def configure(path: str) -> None:
    global _PATH
    _PATH = path


@contextmanager
def db(immediate: bool = False):
    conn = sqlite3.connect(_PATH)
    conn.row_factory = sqlite3.Row
    if immediate:
        # 先拿写锁再读，避免两个并发回报都读到「未办结」后各执行一次，
        # 导致移船/水位重复处理。
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    parent = os.path.dirname(os.path.abspath(_PATH))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with LOCK, db() as conn:
        conn.executescript(SCHEMA)
        # 旧库升级：参赛代码建出的 lockages 没有 executed_at。
        cols = {r["name"] for r in conn.execute(
            "PRAGMA table_info(lockages)")}
        if "executed_at" not in cols:
            conn.execute("ALTER TABLE lockages ADD COLUMN executed_at TEXT")
        # 旧实现里，非当前闸次与已结束方案的闸次必定已执行过，补上标记
        # （当前闸次若报齐未办结，保持 NULL，作为待办结遗留状态）。
        conn.execute(
            "UPDATE lockages SET executed_at=?"
            " WHERE executed_at IS NULL AND ("
            "   plan_id IN (SELECT id FROM plans WHERE status='done')"
            "   OR no < (SELECT current_no FROM plans p WHERE p.id=plan_id)"
            " )",
            (_now(),),
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- 闸室与全局参数 ----------

def put_config(chambers: list[dict], combined_cost: float) -> None:
    with db() as conn:
        conn.execute("DELETE FROM chambers")
        for ch in chambers:
            conn.execute(
                "INSERT INTO chambers (id, level, length_limit, single_cost)"
                " VALUES (?,?,?,?)",
                (ch["id"], ch["level"], ch["length_limit"], ch["single_cost"]),
            )
        conn.execute(
            "INSERT INTO config (key, value) VALUES ('combined_cost', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (combined_cost,),
        )


def get_config() -> dict | None:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, level, length_limit, single_cost FROM chambers"
            " ORDER BY rowid"
        ).fetchall()
        row = conn.execute(
            "SELECT value FROM config WHERE key='combined_cost'"
        ).fetchone()
    if len(rows) != 2 or row is None:
        return None
    return {
        "chambers": [dict(r) for r in rows],
        "combined_cost": row["value"],
    }


def flip_chamber(conn, chamber_id: str) -> None:
    conn.execute(
        "UPDATE chambers SET level = CASE level WHEN 'up' THEN 'down'"
        " ELSE 'up' END WHERE id=?",
        (chamber_id,),
    )


# ---------- 船只登记 ----------

def waiting_ships(side: str | None = None) -> list[dict]:
    sql = ("SELECT ship_id, side, seq, length, status FROM ships"
           " WHERE status='waiting'")
    args: tuple = ()
    if side:
        sql += " AND side=?"
        args = (side,)
    sql += " ORDER BY side, seq"
    with db() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def find_waiting_ship(ship_id: str) -> dict | None:
    with db() as conn:
        row = conn.execute(
            "SELECT ship_id, side, seq, length, status FROM ships"
            " WHERE ship_id=? AND status='waiting'",
            (ship_id,),
        ).fetchone()
    return dict(row) if row else None


def add_ship(ship_id: str, side: str, length: float) -> int:
    """按到达顺序登记，返回该侧序号（从 1 起）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS mx FROM ships"
            " WHERE side=? AND status='waiting'",
            (side,),
        ).fetchone()
        seq = row["mx"] + 1
        conn.execute(
            "INSERT INTO ships (ship_id, side, seq, length) VALUES (?,?,?,?)",
            (ship_id, side, seq, length),
        )
    return seq


def mark_ship(ship_id: str, status: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE ships SET status=? WHERE ship_id=? AND status='waiting'",
            (status, ship_id),
        )


# ---------- 方案与闸次 ----------

def create_plan(total_water: float, lockages: list[dict]) -> int:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO plans (status, total_water, current_no, created_at)"
            " VALUES ('active', ?, 1, ?)",
            (total_water, _now()),
        )
        plan_id = cur.lastrowid
        for lk in lockages:
            conn.execute(
                "INSERT INTO lockages (plan_id, no, mode, cost, ops)"
                " VALUES (?,?,?,?,?)",
                (plan_id, lk["no"], lk["mode"], lk["cost"],
                 json.dumps(lk["ops"], ensure_ascii=False)),
            )
    return plan_id


def _plan_row(conn, sql_tail: str, args: tuple = ()):
    return conn.execute(
        "SELECT id, status, total_water, current_no, created_at"
        f" FROM plans {sql_tail}", args,
    ).fetchone()


def active_plan() -> dict | None:
    with db() as conn:
        row = _plan_row(conn, "WHERE status='active' ORDER BY id DESC LIMIT 1")
    return dict(row) if row else None


def latest_plan() -> dict | None:
    with db() as conn:
        row = _plan_row(conn, "ORDER BY id DESC LIMIT 1")
    return dict(row) if row else None


def plan_lockages(plan_id: int) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, no, mode, cost, ops, executed_at FROM lockages"
            " WHERE plan_id=? ORDER BY no",
            (plan_id,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["ops"] = json.loads(d["ops"])
        out.append(d)
    return out


def get_lockage(plan_id: int, no: int) -> dict | None:
    with db() as conn:
        row = conn.execute(
            "SELECT id, no, mode, cost, ops, executed_at FROM lockages"
            " WHERE plan_id=? AND no=?",
            (plan_id, no),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["ops"] = json.loads(d["ops"])
    return d


def update_lockage_ops(lockage_id: int, ops: list[dict]) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE lockages SET ops=? WHERE id=?",
            (json.dumps(ops, ensure_ascii=False), lockage_id),
        )


# ---------- 回报与执行 ----------

def reports_for(lockage_id: int) -> list[str]:
    with db() as conn:
        rows = conn.execute(
            "SELECT chamber_id FROM reports WHERE lockage_id=? ORDER BY rowid",
            (lockage_id,),
        ).fetchall()
    return [r["chamber_id"] for r in rows]


def _needed_chambers(lockage: dict) -> list[str]:
    return [op["chamber"] for op in lockage["ops"]]


def lockage_is_complete(lockage: dict, reported: list[str]) -> bool:
    needed = _needed_chambers(lockage)
    return all(c in reported for c in needed)


def _execute_lockage(conn, plan_id: int, lockage: dict) -> dict:
    """在给定事务内移出本批船、切水位、推进到下一闸并打办结标记。"""
    passed: list[str] = []
    flipped: list[str] = []
    for op in lockage["ops"]:
        for sid in op["ships"]:
            cur = conn.execute(
                "UPDATE ships SET status='passed'"
                " WHERE ship_id=? AND status='waiting'",
                (sid,),
            )
            if cur.rowcount:
                passed.append(sid)
        flip_chamber(conn, op["chamber"])
        flipped.append(op["chamber"])
    row = conn.execute(
        "SELECT MAX(no) AS mx FROM lockages WHERE plan_id=?",
        (plan_id,),
    ).fetchone()
    if lockage["no"] >= row["mx"]:
        conn.execute(
            "UPDATE plans SET status='done' WHERE id=?", (plan_id,))
        next_no = None
    else:
        next_no = lockage["no"] + 1
        conn.execute(
            "UPDATE plans SET current_no=? WHERE id=?",
            (next_no, plan_id),
        )
    conn.execute(
        "UPDATE lockages SET executed_at=? WHERE id=?",
        (_now(), lockage["id"]),
    )
    levels = {
        r["id"]: r["level"]
        for r in conn.execute("SELECT id, level FROM chambers")
    }
    return {"passed": passed, "flipped": flipped, "next_no": next_no,
            "levels": levels}


def record_report(plan_id: int, lockage: dict, chamber_id: str) -> dict:
    """在同一事务内登记回报；各室报齐则同时办结本闸。

    回报与办结（移船、切水位、推进/结束）要么全落库，要么全不落库，
    避免末报已收下、却因进程中断而卡在「已报齐未办结」。
    若该闸已办结（executed_at 非空），不会重复执行。
    """
    with db(immediate=True) as conn:
        # 事务内重新读取，避免传入快照与库内不一致
        plan = conn.execute(
            "SELECT current_no, status FROM plans WHERE id=?",
            (plan_id,),
        ).fetchone()
        row = conn.execute(
            "SELECT id, no, mode, cost, ops, executed_at FROM lockages"
            " WHERE id=?",
            (lockage["id"],),
        ).fetchone()
        if row is None or plan is None:
            return {
                "stale": True,
                "inserted": False,
                "reported": [],
                "needed": [],
                "awaiting_reports": [],
                "done": False,
                "already_executed": False,
                "outcome": None,
            }
        lk = dict(row)
        lk["ops"] = json.loads(lk["ops"])
        needed = _needed_chambers(lk)
        reported = [r["chamber_id"] for r in conn.execute(
            "SELECT chamber_id FROM reports WHERE lockage_id=?"
            " ORDER BY rowid", (lk["id"],))]
        # 跨进程并发下，方案可能已推进：旧闸不再收报、也不重复办结。
        if (plan is None or plan["status"] != "active"
                or plan["current_no"] != lk["no"]):
            return {
                "stale": True,
                "inserted": False,
                "reported": reported,
                "needed": needed,
                "awaiting_reports": [c for c in needed if c not in reported],
                "done": lockage_is_complete(lk, reported),
                "already_executed": lk["executed_at"] is not None,
                "outcome": None,
            }
        inserted = conn.execute(
            "INSERT OR IGNORE INTO reports (lockage_id, chamber_id,"
            " reported_at) VALUES (?,?,?)",
            (lk["id"], chamber_id, _now()),
        ).rowcount > 0
        reported = [r["chamber_id"] for r in conn.execute(
            "SELECT chamber_id FROM reports WHERE lockage_id=?"
            " ORDER BY rowid", (lk["id"],))]
        done = all(c in reported for c in needed)
        outcome = None
        already_executed = lk["executed_at"] is not None
        if done and not already_executed:
            outcome = _execute_lockage(conn, plan_id, lk)
    return {
        "stale": False,
        "inserted": inserted,
        "reported": reported,
        "needed": needed,
        "awaiting_reports": [c for c in needed if c not in reported],
        "done": done,
        "already_executed": already_executed,
        "outcome": outcome,
    }


def finalize_pending(plan_id: int) -> dict | None:
    """把当前闸次「已报齐却未办结」的遗留状态一次办结。

    用于旧库升级：末报已落库但办结标记为空（旧实现分两笔事务）。
    无须重新回报。返回办结结果；当前闸次未报齐或已办结则返回 None。
    """
    with db(immediate=True) as conn:
        plan = conn.execute(
            "SELECT current_no FROM plans WHERE id=? AND status='active'",
            (plan_id,),
        ).fetchone()
        if not plan:
            return None
        row = conn.execute(
            "SELECT id, no, mode, cost, ops, executed_at FROM lockages"
            " WHERE plan_id=? AND no=?",
            (plan_id, plan["current_no"]),
        ).fetchone()
        if not row:
            return None
        lk = dict(row)
        lk["ops"] = json.loads(lk["ops"])
        if lk["executed_at"] is not None:
            return None
        reported = [r["chamber_id"] for r in conn.execute(
            "SELECT chamber_id FROM reports WHERE lockage_id=?"
            " ORDER BY rowid", (lk["id"],))]
        if not lockage_is_complete(lk, reported):
            return None
        return _execute_lockage(conn, plan_id, lk)


def reset_all() -> None:
    """清空船只、方案、闸次、回报；保留闸室参数（水位维持现状）。"""
    with db() as conn:
        for table in ("reports", "lockages", "plans", "ships"):
            conn.execute(f"DELETE FROM {table}")
