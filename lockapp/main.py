"""双室船闸值班演练 FastAPI 服务。

流程：填参数( PUT /config ) → 登记船只( POST /ships ) → 开办( POST /open )
→ 逐闸次回报( POST /report ) → 全部送完。期间可撤走未锁定船只
( POST /withdraw )，可随时查看现场( GET /state )与在办闸次( GET /current )。
"""
from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import db, planner
from .schemas import ConfigIn, ReportIn, ShipIn, WithdrawIn

MAX_SHIPS_PER_SIDE = 12


def _r6(x: float) -> float:
    return round(float(x), 6)


def _lockage_view(lk: dict, current_no: int | None,
                  reported: list[str] | None = None) -> dict:
    if current_no is None or lk["no"] < current_no:
        status = "done"
    elif lk["no"] == current_no:
        status = "current"  # 在办（已锁定）
    else:
        status = "pending"
    view = {
        "no": lk["no"],
        "mode": lk["mode"],
        "cost": _r6(lk["cost"]),
        "status": status,
        "ops": lk["ops"],
    }
    if reported is not None:
        view["reported"] = reported
        needed = [op["chamber"] for op in lk["ops"]]
        view["awaiting_reports"] = [c for c in needed if c not in reported]
        # 各室已报齐、办结标记却未落库：中断遗留的待办结闸次。
        view["pending_finalize"] = (
            status == "current" and lk.get("executed_at") is None
            and not view["awaiting_reports"]
        )
    return view


def _plan_view(plan: dict) -> dict:
    lockages = db.plan_lockages(plan["id"])
    current_no = plan["current_no"] if plan["status"] == "active" else None
    cur_reported: list[str] = []
    if plan["status"] == "active":
        cur = next((l for l in lockages if l["no"] == plan["current_no"]), None)
        if cur:
            cur_reported = db.reports_for(cur["id"])
    return {
        "plan_id": plan["id"],
        "status": plan["status"],
        "total_water": _r6(plan["total_water"]),
        "current_no": plan["current_no"] if plan["status"] == "active" else None,
        "created_at": plan["created_at"],
        "lockages": [
            _lockage_view(
                lk, current_no,
                cur_reported if lk["no"] == plan["current_no"]
                and plan["status"] == "active" else None,
            )
            for lk in lockages
        ],
    }


def _current_lockage_of(plan: dict) -> dict | None:
    return db.get_lockage(plan["id"], plan["current_no"])


def _pending_finalize(plan: dict) -> dict | None:
    """当前闸各室已报齐却未办结（中断遗留）时，一次办结并返回结果。"""
    return db.finalize_pending(plan["id"])


def _execute_payload(outcome: dict) -> dict:
    return {
        "passed_ships": outcome["passed"],
        "flipped_chambers": outcome["flipped"],
        "levels": outcome["levels"],
    }


def create_app() -> FastAPI:
    app = FastAPI(
        title="双室船闸值班演练",
        version="1.0.0",
        description="双室船闸调度演练：最省水方案编制、逐闸次回报执行、"
                    "SQLite 持久化，重启可续办。",
    )
    db.init_db()

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    # ---------- 参数填报 ----------

    @app.put("/config", summary="填各室水位、限长、单用耗水量及两室联用总耗水量")
    def put_config(cfg: ConfigIn):
        with db.LOCK:
            if db.active_plan():
                raise HTTPException(
                    409, "已有在办演练，不能改参数；请先送完或 /reset")
            db.put_config([c.model_dump() for c in cfg.chambers],
                          cfg.combined_cost)
            return {"ok": True, "config": db.get_config()}

    # ---------- 船只登记 ----------

    @app.post("/ships", summary="按到达顺序登记船只（每侧最多 12 艘）",
              status_code=201)
    def register_ship(ship: ShipIn):
        with db.LOCK:
            if db.find_waiting_ship(ship.ship_id):
                raise HTTPException(409, f"船号 {ship.ship_id} 已在候闸队伍中")
            waiting = db.waiting_ships(ship.side)
            if len(waiting) >= MAX_SHIPS_PER_SIDE:
                raise HTTPException(
                    409, f"{'上游' if ship.side == 'up' else '下游'}"
                         f"登记已满 {MAX_SHIPS_PER_SIDE} 艘")
            seq = db.add_ship(ship.ship_id, ship.side, ship.length)
            return {"ok": True, "ship_id": ship.ship_id, "side": ship.side,
                    "position": seq}

    # ---------- 开办 ----------

    @app.post("/open", summary="开办：按当前候闸队伍和水位求最省水方案，锁定首闸")
    def open_drill():
        with db.LOCK:
            cfg = db.get_config()
            if not cfg:
                raise HTTPException(409, "请先 PUT /config 填写闸室参数")
            if db.active_plan():
                raise HTTPException(
                    409, "已有在办演练；请先送完或 /reset 后重新开办")
            ups = db.waiting_ships("up")
            downs = db.waiting_ships("down")
            if not ups and not downs:
                raise HTTPException(409, "当前无候闸船只，无需开办")

            chambers = [
                planner.ChamberCfg(
                    id=c["id"], level=c["level"],
                    limit=c["length_limit"], single_cost=c["single_cost"])
                for c in cfg["chambers"]
            ]
            up_pairs = [(s["ship_id"], s["length"]) for s in ups]
            down_pairs = [(s["ship_id"], s["length"]) for s in downs]

            stuck = planner.stuck_ships(chambers, up_pairs + down_pairs)
            if stuck:
                raise HTTPException(status_code=409, detail={
                    "message": "无解：以下船只超过任一闸室限长，无法通过；"
                               "现场照旧",
                    "stuck_ships": stuck,
                })
            result = planner.solve(
                chambers, cfg["combined_cost"], up_pairs, down_pairs)
            if result is None:
                raise HTTPException(status_code=409, detail={
                    "message": "无解：现有水位与限长组合下无法送完所有船；"
                               "现场照旧",
                    "stuck_ships": [sid for sid, _ in up_pairs + down_pairs],
                })
            lockages, total = result
            plan_id = db.create_plan(total, lockages)
            plan = db.active_plan()
            view = _plan_view(plan)
            view["message"] = f"方案已开立（plan {plan_id}），首闸已锁定"
            return view

    # ---------- 查询 ----------

    @app.get("/state", summary="查看现场：闸室水位、候闸队伍、在办方案")
    def get_state():
        cfg = db.get_config()
        plan = db.active_plan()
        return {
            "config": cfg,
            "queues": {
                "up": db.waiting_ships("up"),
                "down": db.waiting_ships("down"),
            },
            "active_plan": _plan_view(plan) if plan else None,
        }

    @app.get("/plan", summary="查看最近一次的方案（含已完成）")
    def get_plan():
        plan = db.latest_plan()
        if not plan:
            raise HTTPException(404, "尚无方案")
        return _plan_view(plan)

    @app.get("/current", summary="查看在办闸次（重启后据此续办）")
    def get_current():
        plan = db.active_plan()
        if not plan:
            return {"active": False, "message": "当前无在办闸次"}
        lk = _current_lockage_of(plan)
        reported = db.reports_for(lk["id"])
        view = _lockage_view(lk, plan["current_no"], reported)
        return {
            "active": True,
            "plan_id": plan["id"],
            "total_water": _r6(plan["total_water"]),
            "lockage": view,
            "awaiting_reports": view["awaiting_reports"],
            "pending_finalize": view["pending_finalize"],
            "message": ("各室已报齐但尚未办结；值班员可 POST /finalize 续办"
                        if view["pending_finalize"]
                        else "按 awaiting_reports 逐室回报"),
        }

    # ---------- 回报 ----------

    @app.post("/report", summary="按闸次号逐室报完；同室重报只算一次，"
                                 "旧回报不推进新闸")
    def report(rep: ReportIn):
        with db.LOCK:
            plan = db.active_plan()
            if not plan:
                raise HTTPException(409, "当前无在办演练")
            cur_no = plan["current_no"]
            if rep.lockage_no != cur_no:
                relation = "旧闸次" if rep.lockage_no < cur_no else "未来闸次"
                return {
                    "accepted": False,
                    "advanced": False,
                    "message": f"第 {rep.lockage_no} 闸为{relation}，"
                               f"在办第 {cur_no} 闸；旧回报不推进新闸",
                    "current_no": cur_no,
                }
            lk = _current_lockage_of(plan)
            needed = [op["chamber"] for op in lk["ops"]]
            if rep.chamber_id not in needed:
                raise HTTPException(
                    409, f"闸室 {rep.chamber_id} 不参与第 {cur_no} 闸"
                         f"（本闸闸室：{needed}）")
            # 回报与报齐后的办结（移船、切水位、推进/结束）在同一事务内落库，
            # 中断后不会出现「已报齐却仍在候闸、下一闸未锁定」。
            result = db.record_report(plan["id"], lk, rep.chamber_id)
            if result["stale"]:
                return {
                    "accepted": False,
                    "advanced": False,
                    "message": "在办闸次已变化，请以 GET /current 为准",
                }
            reported = result["reported"]
            outcome = result["outcome"]
            resp = {
                "accepted": True,
                "advanced": outcome is not None,
                "lockage_no": cur_no,
                "reported": reported,
                "awaiting_reports": result["awaiting_reports"],
                "duplicate_report": not result["inserted"],
                "message": "回报已登记" if result["inserted"]
                           else "该室本闸次已报过，重报只算一次",
            }
            if outcome is None:
                if result["done"]:
                    resp["message"] = ("本闸已办结，重报不重复执行，"
                                       "也不记到下一闸")
                return resp
            # 本闸各室报完：已在本事务内完成移船、切水位、推进/结束
            resp["executed"] = _execute_payload(outcome)
            prefix = ("该室本闸次已报过（重报只算一次），"
                      if not result["inserted"] else "")
            if outcome["next_no"] is None:
                resp["message"] = prefix + "本闸报完，方案执行完毕，所有船已送完"
                resp["plan_status"] = "done"
            else:
                nxt = db.get_lockage(plan["id"], outcome["next_no"])
                resp["message"] = (prefix + f"本闸报完，已推进并锁定第 "
                                   f"{outcome['next_no']} 闸")
                resp["next_lockage"] = _lockage_view(
                    nxt, outcome["next_no"], [])
            return resp

    @app.post("/finalize", summary="续办中断遗留的待办结闸次"
                                   "（各室已报齐、办结未落库）")
    def finalize():
        with db.LOCK:
            plan = db.active_plan()
            if not plan:
                return {"finalized": False,
                        "message": "当前无在办演练，无待办结闸次"}
            outcome = _pending_finalize(plan)
            if outcome is None:
                lk = _current_lockage_of(plan)
                reported = db.reports_for(lk["id"])
                needed = [op["chamber"] for op in lk["ops"]]
                return {
                    "finalized": False,
                    "message": "当前闸次尚未报齐（或已办结），无法续办",
                    "awaiting_reports": [c for c in needed
                                         if c not in reported],
                }
            resp = {
                "finalized": True,
                "executed": _execute_payload(outcome),
            }
            if outcome["next_no"] is None:
                resp["message"] = ("遗留闸次已办结，方案执行完毕，"
                                   "所有船已送完")
                resp["plan_status"] = "done"
            else:
                nxt = db.get_lockage(plan["id"], outcome["next_no"])
                resp["message"] = (f"遗留闸次已办结，已推进并锁定第 "
                                   f"{outcome['next_no']} 闸")
                resp["next_lockage"] = _lockage_view(
                    nxt, outcome["next_no"], [])
            return resp

    # ---------- 撤船 ----------

    @app.post("/withdraw", summary="撤走船只（仅未锁定的船可撤）")
    def withdraw(req: WithdrawIn):
        with db.LOCK:
            ship = db.find_waiting_ship(req.ship_id)
            if not ship:
                raise HTTPException(
                    404, f"船号 {req.ship_id} 不在候闸队伍中")
            plan = db.active_plan()
            if plan:
                cur = _current_lockage_of(plan)
                locked = {sid for op in cur["ops"] for sid in op["ships"]}
                if req.ship_id in locked:
                    raise HTTPException(
                        409, f"船 {req.ship_id} 在在办第 {plan['current_no']}"
                             f" 闸中已锁定，不能撤走")
                # 从后续未锁定闸次中移除该船
                for lk in db.plan_lockages(plan["id"]):
                    if lk["no"] <= plan["current_no"]:
                        continue
                    changed = False
                    for op in lk["ops"]:
                        if req.ship_id in op["ships"]:
                            op["ships"].remove(req.ship_id)
                            changed = True
                    if changed:
                        db.update_lockage_ops(lk["id"], lk["ops"])
            db.mark_ship(req.ship_id, "withdrawn")
            return {"ok": True, "ship_id": req.ship_id,
                    "message": "已撤走（未锁定，允许撤离）"}

    # ---------- 重置 ----------

    @app.post("/reset", summary="清空船只与方案（保留闸室参数）")
    def reset():
        with db.LOCK:
            db.reset_all()
            return {"ok": True, "message": "已清空船只、方案与回报记录；"
                                           "闸室参数保留"}

    return app


app = create_app()
