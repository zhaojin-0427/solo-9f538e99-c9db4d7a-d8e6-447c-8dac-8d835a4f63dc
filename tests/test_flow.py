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


def test_reset(client):
    _config(client)
    _ship(client, "s1", "up", 10)
    client.post("/open")
    assert client.post("/reset").status_code == 200
    st = client.get("/state").json()
    assert st["queues"]["up"] == [] and st["active_plan"] is None
    assert st["config"] is not None  # 参数保留
