"""关键流程自测：最省水方案、逐室回报、撤船、无解、上限、重启续办。"""
import pytest
from fastapi.testclient import TestClient

from lockapp import db
from lockapp.main import create_app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCK_DB_PATH", str(tmp_path / "test.db"))
    db.configure(str(tmp_path / "test.db"))
    return TestClient(create_app())


def _config(c, a_level="up", b_level="down", a_cost=10, b_cost=8,
            combined=12, a_limit=100, b_limit=100):
    return c.put("/config", json={
        "chambers": [
            {"id": "A", "level": a_level, "length_limit": a_limit,
             "single_cost": a_cost},
            {"id": "B", "level": b_level, "length_limit": b_limit,
             "single_cost": b_cost},
        ],
        "combined_cost": combined,
    })


def _ship(c, sid, side, length):
    return c.post("/ships", json={"ship_id": sid, "side": side,
                                  "length": length})


def _report(c, no, chamber):
    return c.post("/report", json={"lockage_no": no, "chamber_id": chamber})


# ---------- 最省水方案与完整回报流程 ----------

def test_combined_plan_and_full_report_flow(client):
    assert _config(client).status_code == 200
    _ship(client, "s1", "up", 50)
    _ship(client, "s2", "up", 40)
    _ship(client, "s3", "down", 60)

    r = client.post("/open")
    assert r.status_code == 200, r.text
    plan = r.json()
    # 联用一次（12）优于两室单用（10+8=18）
    assert plan["total_water"] == 12
    assert len(plan["lockages"]) == 1
    lk = plan["lockages"][0]
    assert lk["mode"] == "combined" and lk["status"] == "current"
    ops = {op["chamber"]: op for op in lk["ops"]}
    assert ops["A"]["side"] == "up" and ops["A"]["ships"] == ["s1", "s2"]
    assert ops["B"]["side"] == "down" and ops["B"]["ships"] == ["s3"]

    # 在办闸次可查
    cur = client.get("/current").json()
    assert cur["active"] and cur["lockage"]["no"] == 1
    assert set(cur["awaiting_reports"]) == {"A", "B"}

    # 旧/未来闸次回报不推进
    r = _report(client, 7, "A").json()
    assert r["accepted"] is False and r["advanced"] is False
    assert r["current_no"] == 1

    # A 室回报，重报只算一次
    r = _report(client, 1, "A").json()
    assert r["accepted"] and not r["advanced"] and r["reported"] == ["A"]
    r = _report(client, 1, "A").json()
    assert "重报只算一次" in r["message"] and r["reported"] == ["A"]

    # 不参与的闸室被拒
    assert _report(client, 1, "C").status_code == 409

    # B 室报完 → 移出本批船、水位切到对岸、方案完成
    r = _report(client, 1, "B").json()
    assert r["advanced"] and r["plan_status"] == "done"
    assert sorted(r["executed"]["passed_ships"]) == ["s1", "s2", "s3"]
    assert r["executed"]["levels"] == {"A": "down", "B": "up"}

    st = client.get("/state").json()
    assert st["queues"]["up"] == [] and st["queues"]["down"] == []
    assert st["active_plan"] is None
    assert client.get("/current").json()["active"] is False


def test_single_lockages_and_stale_report_after_advance(client):
    # 两室水位同侧、联用过贵不可用；A 往返两趟最省
    _config(client, a_level="up", b_level="up", a_cost=10, b_cost=10,
            combined=100)
    _ship(client, "s1", "up", 30)
    _ship(client, "s2", "down", 30)
    plan = client.post("/open").json()
    assert plan["total_water"] == 20
    assert [lk["no"] for lk in plan["lockages"]] == [1, 2]
    assert plan["lockages"][0]["ops"][0]["ships"] == ["s1"]
    assert plan["lockages"][1]["ops"][0]["side"] == "down"

    # 未来闸次回报被拒
    r = _report(client, 2, "A").json()
    assert r["accepted"] is False and "未来闸次" in r["message"]

    assert _report(client, 1, "A").json()["advanced"] is True
    # 旧回报不推进新闸
    r = _report(client, 1, "A").json()
    assert r["accepted"] is False and "旧闸次" in r["message"]
    assert client.get("/current").json()["lockage"]["no"] == 2
    # 正确回报第 2 闸
    r = _report(client, 2, "A").json()
    assert r["advanced"] and r["plan_status"] == "done"


def test_empty_lockage_for_water_transfer(client):
    # 两室水位都在上游，船在下游：须先空闸调水
    _config(client, a_level="up", b_level="up", a_cost=5, b_cost=10,
            combined=3)
    _ship(client, "s1", "down", 30)
    plan = client.post("/open").json()
    assert plan["total_water"] == 10
    l1, l2 = plan["lockages"]
    assert l1["mode"] == "single" and l1["ops"][0]["ships"] == []  # 空闸
    assert l1["ops"][0]["chamber"] == "A" and l1["ops"][0]["side"] == "up"
    assert l2["ops"][0]["ships"] == ["s1"] and l2["ops"][0]["side"] == "down"


# ---------- 撤船 ----------

def test_withdraw_rules(client):
    # B 室与联用都极贵，最优为 A 室单用往返
    _config(client, a_level="up", b_level="down", a_limit=50, b_limit=100,
            b_cost=100, combined=200)
    _ship(client, "s1", "up", 40)
    _ship(client, "s2", "up", 40)
    _ship(client, "s3", "up", 40)
    plan = client.post("/open").json()
    # 限长 50 → 每闸只能载一艘，s1 在首闸锁定，s2/s3 未锁定
    assert plan["lockages"][0]["ops"][0]["ships"] == ["s1"]

    # 锁定船不可撤
    r = client.post("/withdraw", json={"ship_id": "s1"})
    assert r.status_code == 409
    # 未锁定船可撤
    r = client.post("/withdraw", json={"ship_id": "s2"})
    assert r.status_code == 200
    # 不存在的船
    assert client.post("/withdraw", json={"ship_id": "s9"}).status_code == 404

    # 后续闸次中 s2 已被移除
    ships_left = [op["ships"] for lk in client.get("/plan").json()["lockages"]
                  for op in lk["ops"]]
    assert not any("s2" in s for s in ships_left)

    # 执行到底：s1、s3 通过，s2 不在其列
    for no in range(1, len(plan["lockages"]) + 1):
        r = _report(client, no, "A").json()
        assert r["accepted"]
    st = client.get("/state").json()
    assert st["queues"]["up"] == []


# ---------- 无解 ----------

def test_no_solution_lists_stuck_and_state_unchanged(client):
    _config(client, a_limit=50, b_limit=50)
    _ship(client, "big", "up", 60)
    _ship(client, "ok", "down", 30)
    before = client.get("/state").json()

    r = client.post("/open")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["stuck_ships"] == ["big"]
    assert "现场照旧" in detail["message"]

    after = client.get("/state").json()
    assert after == before  # 现场照旧：队伍、水位、方案均未变


# ---------- 登记约束 ----------

def test_registration_limits(client):
    _config(client)
    for i in range(12):
        assert _ship(client, f"u{i}", "up", 10).status_code == 201
    r = _ship(client, "u12", "up", 10)
    assert r.status_code == 409 and "12" in r.json()["detail"]
    # 另一侧不受影响；重复船号被拒
    assert _ship(client, "d0", "down", 10).status_code == 201
    assert _ship(client, "u0", "down", 10).status_code == 409


def test_open_guards(client):
    # 未填参数
    assert client.post("/open").status_code == 409
    _config(client)
    # 无船
    assert client.post("/open").status_code == 409
    _ship(client, "s1", "up", 10)
    assert client.post("/open").status_code == 200
    # 重复开办
    assert client.post("/open").status_code == 409
    # 在办期间改参数被拒
    assert _config(client).status_code == 409


# ---------- 重启续办 ----------

def test_restart_resume(tmp_path, monkeypatch):
    path = str(tmp_path / "restart.db")
    monkeypatch.setenv("LOCK_DB_PATH", path)
    db.configure(path)

    c1 = TestClient(create_app())
    _config(c1)
    _ship(c1, "s1", "up", 50)
    _ship(c1, "s2", "down", 60)
    c1.post("/open")
    r = _report(c1, 1, "A").json()
    assert r["accepted"] and not r["advanced"]

    # 模拟重启：同一数据库文件，新建应用实例
    c2 = TestClient(create_app())
    cur = c2.get("/current").json()
    assert cur["active"] and cur["lockage"]["no"] == 1
    assert cur["lockage"]["reported"] == ["A"]
    assert cur["awaiting_reports"] == ["B"]

    # 续办：B 室报完即完成
    r = _report(c2, 1, "B").json()
    assert r["advanced"] and r["plan_status"] == "done"
    assert c2.get("/state").json()["config"]["chambers"][0]["level"] == "down"


# ---------- 末报中断：已报齐未办结 ----------

def _record_last_report_without_execute(path, lockage_no, chamber_id):
    """模拟旧实现：末报已提交，进程在办结前中断（未移船/切水位/推进）。"""
    import sqlite3
    conn = sqlite3.connect(path)
    lockage_id = conn.execute(
        "SELECT id FROM lockages WHERE no=?", (lockage_no,)).fetchone()[0]
    conn.execute(
        "INSERT OR IGNORE INTO reports (lockage_id, chamber_id, reported_at)"
        " VALUES (?,?,?)", (lockage_id, chamber_id, "2026-01-01T00:00:00+00:00"))
    # 旧库字段：executed_at 为 NULL 正是遗留状态
    conn.execute("UPDATE lockages SET executed_at=NULL WHERE id=?",
                 (lockage_id,))
    conn.commit()
    conn.close()


def test_last_report_interrupted_reported_state_survives_restart(
        tmp_path, monkeypatch):
    path = str(tmp_path / "interrupted.db")
    monkeypatch.setenv("LOCK_DB_PATH", path)
    db.configure(path)

    c1 = TestClient(create_app())
    _config(c1)  # 联用一闸：A 上游、B 下游
    _ship(c1, "s1", "up", 50)
    _ship(c1, "s2", "down", 60)
    c1.post("/open")
    _report(c1, 1, "A")
    _record_last_report_without_execute(path, 1, "B")

    # 重启：已确认收到的末报必须保留，且能看出卡在待办结
    c2 = TestClient(create_app())
    cur = c2.get("/current").json()
    assert cur["active"] and cur["lockage"]["no"] == 1
    assert cur["lockage"]["reported"] == ["A", "B"]
    assert cur["awaiting_reports"] == []
    assert cur["pending_finalize"] is True
    # 报齐前队伍与水位照旧
    st = c2.get("/state").json()
    assert [s["ship_id"] for s in st["queues"]["up"]] == ["s1"]
    assert [s["ship_id"] for s in st["queues"]["down"]] == ["s2"]
    levels = {c["id"]: c["level"] for c in st["config"]["chambers"]}
    assert levels == {"A": "up", "B": "down"}

    # 值班员查到待办结后接着办：无须重新回报
    r = c2.post("/finalize").json()
    assert r["finalized"] is True and r["plan_status"] == "done"
    assert sorted(r["executed"]["passed_ships"]) == ["s1", "s2"]
    assert r["executed"]["levels"] == {"A": "down", "B": "up"}
    assert c2.get("/current").json()["active"] is False
    st = c2.get("/state").json()
    assert st["queues"]["up"] == [] and st["queues"]["down"] == []


def test_interrupted_last_report_can_also_be_finalized_by_resending(
        tmp_path, monkeypatch):
    path = str(tmp_path / "resend.db")
    monkeypatch.setenv("LOCK_DB_PATH", path)
    db.configure(path)

    c1 = TestClient(create_app())
    _config(c1)
    _ship(c1, "s1", "up", 50)
    _ship(c1, "s2", "down", 60)
    c1.post("/open")
    _report(c1, 1, "A")
    _record_last_report_without_execute(path, 1, "B")

    c2 = TestClient(create_app())
    # 重发末报：只算一次，但把遗留闸次接着办结
    r = _report(c2, 1, "B").json()
    assert r["accepted"] and r["advanced"] and r["plan_status"] == "done"
    assert r["reported"] == ["A", "B"]
    assert "重报只算一次" in r["message"]
    assert sorted(r["executed"]["passed_ships"]) == ["s1", "s2"]
    # 再重报一次：本轮已办结、无在办演练，拒绝且不重复办结
    rr = _report(c2, 1, "B")
    assert rr.status_code == 409
    st = c2.get("/state").json()
    assert st["active_plan"] is None
    assert st["queues"]["up"] == [] and st["queues"]["down"] == []


def test_duplicate_last_report_does_not_execute_next_lockage(
        tmp_path, monkeypatch):
    # 两闸单用：第 1 闸报齐后重报必须停在旧闸，不能把办结记到第 2 闸
    path = str(tmp_path / "dup.db")
    monkeypatch.setenv("LOCK_DB_PATH", path)
    db.configure(path)
    c = TestClient(create_app())
    _config(c, a_level="up", b_level="up", a_cost=10, b_cost=10,
            combined=100)
    _ship(c, "s1", "up", 30)
    _ship(c, "s2", "down", 30)
    assert c.post("/open").json()["total_water"] == 20

    r = _report(c, 1, "A").json()
    assert r["advanced"] is True
    assert r["next_lockage"]["no"] == 2 and r["next_lockage"]["status"] == "current"
    # 第 2 闸尚未报，队伍只剩 s2，水位已切
    st = c.get("/state").json()
    assert [s["ship_id"] for s in st["queues"]["up"]] == []
    assert [s["ship_id"] for s in st["queues"]["down"]] == ["s2"]

    # 第 1 闸末报重发：旧闸次，不推进第 2 闸、不重复执行
    before = c.get("/state").json()
    r = _report(c, 1, "A").json()
    assert r["accepted"] is False and r["advanced"] is False
    assert c.get("/state").json() == before
    assert c.get("/current").json()["lockage"]["no"] == 2

    # 第 2 闸正常报完
    r = _report(c, 2, "A").json()
    assert r["advanced"] and r["plan_status"] == "done"


def test_legacy_db_upgrade_finalizes_stuck_lockage_without_reports(
        tmp_path, monkeypatch):
    """旧 SQLite 卷：已报齐却卡住的闸次，升级后无须重新回报即可办结。"""
    import sqlite3
    path = str(tmp_path / "legacy.db")
    monkeypatch.setenv("LOCK_DB_PATH", path)
    db.configure(path)

    # 先按旧结构建库并写入现场（无 executed_at 列）
    c0 = TestClient(create_app())
    _config(c0)
    _ship(c0, "s1", "up", 50)
    _ship(c0, "s2", "down", 60)
    c0.post("/open")
    _report(c0, 1, "A")
    conn = sqlite3.connect(path)
    # 回退成旧结构
    conn.execute("DROP TABLE lockages")
    conn.execute(
        "CREATE TABLE lockages (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " plan_id INTEGER NOT NULL REFERENCES plans(id),"
        " no INTEGER NOT NULL, mode TEXT NOT NULL, cost REAL NOT NULL,"
        " ops TEXT NOT NULL, UNIQUE (plan_id, no))")
    # 重建第 1 闸原始 ops
    import json as _json
    conn.execute(
        "INSERT INTO lockages (id, plan_id, no, mode, cost, ops)"
        " VALUES (1, 1, 1, 'combined', 12, ?)",
        (_json.dumps([
            {"chamber": "A", "side": "up", "ships": ["s1"]},
            {"chamber": "B", "side": "down", "ships": ["s2"]},
        ]),))
    # 旧实现分两笔事务：末报已提交，办结未执行
    conn.execute("DELETE FROM reports")
    conn.execute(
        "INSERT INTO reports (lockage_id, chamber_id, reported_at)"
        " VALUES (1, 'A', '2026-01-01T00:00:00+00:00'),"
        "        (1, 'B', '2026-01-01T00:00:00+00:00')")
    conn.commit()
    conn.close()

    # 升级启动：init_db 自动补 executed_at 列
    c = TestClient(create_app())
    cols = sqlite3.connect(path).execute(
        "PRAGMA table_info(lockages)").fetchall()
    assert any(row[1] == "executed_at" for row in cols)

    cur = c.get("/current").json()
    assert cur["pending_finalize"] is True
    assert cur["lockage"]["reported"] == ["A", "B"]
    # 照原船单办结：无须重新回报
    r = c.post("/finalize").json()
    assert r["finalized"] is True
    assert sorted(r["executed"]["passed_ships"]) == ["s1", "s2"]
    assert r["executed"]["levels"] == {"A": "down", "B": "up"}
    assert c.get("/state").json()["queues"]["up"] == []


def test_finalize_when_nothing_pending(client):
    _config(client)
    _ship(client, "s1", "up", 10)
    client.post("/open")
    r = client.post("/finalize").json()
    assert r["finalized"] is False
    assert r["awaiting_reports"] == ["A"] or r["awaiting_reports"] == []
    # 未报齐时不能越权办结
    assert r["awaiting_reports"] == ["A"]


def test_last_report_and_execution_are_one_transaction(tmp_path, monkeypatch,
                                                        client):
    """末报落库与办结不可拆分：办结中途失败则整笔回滚，不留半截状态。"""
    _config(client)
    _ship(client, "s1", "up", 50)
    _ship(client, "s2", "down", 60)
    client.post("/open")
    assert _report(client, 1, "A").json()["advanced"] is False

    from lockapp import db as dbmod

    def boom(conn, plan_id, lk):
        raise RuntimeError("模拟办结中途进程失败")

    original = dbmod._execute_lockage
    monkeypatch.setattr(dbmod, "_execute_lockage", boom)
    with pytest.raises(RuntimeError):
        _report(client, 1, "B")
    # 末报也必须回滚：库里不能出现「已报齐未办结」的半截状态
    assert client.get("/current").json()["lockage"]["reported"] == ["A"]
    st = client.get("/state").json()
    assert [s["ship_id"] for s in st["queues"]["up"]] == ["s1"]
    levels = {c["id"]: c["level"] for c in st["config"]["chambers"]}
    assert levels == {"A": "up", "B": "down"}

    # 恢复后重发末报：正常办结，且只执行一次
    monkeypatch.setattr(dbmod, "_execute_lockage", original)
    r = _report(client, 1, "B").json()
    assert r["advanced"] and r["plan_status"] == "done"
    assert sorted(r["executed"]["passed_ships"]) == ["s1", "s2"]


def test_reset(client):
    _config(client)
    _ship(client, "s1", "up", 10)
    client.post("/open")
    assert client.post("/reset").status_code == 200
    st = client.get("/state").json()
    assert st["queues"]["up"] == [] and st["active_plan"] is None
    assert st["config"] is not None  # 参数保留


def test_plan_view_reports_pending_finalize_on_state(client, tmp_path,
                                                     monkeypatch):
    # /state 与 /plan 也能看出待办结（值班员不必只依赖 /current）
    _config(client)
    _ship(client, "s1", "up", 50)
    _ship(client, "s2", "down", 60)
    client.post("/open")
    _report(client, 1, "A")
    path = db._PATH
    _record_last_report_without_execute(path, 1, "B")

    st = client.get("/state").json()
    lk = st["active_plan"]["lockages"][0]
    assert lk["reported"] == ["A", "B"]
    assert lk["pending_finalize"] is True
    assert st["active_plan"]["current_no"] == 1
