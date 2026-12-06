"""双室船闸最省水调度规划。

模型：
- 两室，各自水位在上游侧("up")或下游侧("down")；
- 每闸次：某室从水位所在侧连续取队首若干船（总船长不超该室限长），
  单室可以空闸调水（取 0 艘）；两室联用须水位相反且各自载船（各 >=1 艘）；
- 闸次完成后该室水位切到对岸，船上岸离隊；
- 目标：送完上、下游全部候闸船，总耗水最小；并列时闸次更少者优先。

状态 = (上游已走船数 i, 下游已走船数 j, 甲室水位, 乙室水位)。
由于每室每次只取队首连续段，队列只需记录已走前缀长度，状态空间很小，
用 Dijkstra（费用非负，优先级为 (累计耗水, 闸次数)）求最优。
"""
from __future__ import annotations

import heapq
from itertools import count
from typing import NamedTuple

UP, DOWN = "up", "down"

_EPS = 1e-9


def flip(side: str) -> str:
    return DOWN if side == UP else UP


class ChamberCfg(NamedTuple):
    id: str
    level: str          # 当前水位所在侧: "up" / "down"
    limit: float        # 限长（单闸次总船长上限）
    single_cost: float  # 单用耗水量


def _max_take(lengths: list[float], start: int, limit: float) -> int:
    """从 start 起连续取船，总船长不超 limit，返回最多可取艘数。"""
    total = 0.0
    k = 0
    while start + k < len(lengths) and total + lengths[start + k] <= limit + _EPS:
        total += lengths[start + k]
        k += 1
    return k


def solve(
    chambers: list[ChamberCfg],
    combined_cost: float,
    up_ships: list[tuple[str, float]],
    down_ships: list[tuple[str, float]],
):
    """求送完所有船的最省水方案。

    chambers: 两个闸室配置（按固定顺序，如 ["A", "B"]）。
    up_ships / down_ships: [(船号, 船长), ...]，队首在前。
    返回 (lockages, total_water)；无解返回 None。
    lockage = {"no", "mode": "single"|"combined", "cost",
               "ops": [{"chamber", "side"(出发侧), "ships": [船号...]}]}
    """
    assert len(chambers) == 2
    up_lens = [ln for _, ln in up_ships]
    down_lens = [ln for _, ln in down_ships]
    n, m = len(up_lens), len(down_lens)

    start = (0, 0, chambers[0].level, chambers[1].level)
    inf = (float("inf"), float("inf"))
    dist = {start: (0.0, 0)}
    parent: dict = {}
    seq = count()
    pq = [((0.0, 0), next(seq), start)]
    goal = None

    while pq:
        d, _, st = heapq.heappop(pq)
        if d != dist.get(st):
            continue
        i, j, la, lb = st
        if i == n and j == m:
            goal = st
            break
        levels = (la, lb)

        # 单室闸次（含空闸调水 k=0）
        for c in (0, 1):
            lvl = levels[c]
            lens = up_lens if lvl == UP else down_lens
            idx = i if lvl == UP else j
            maxk = _max_take(lens, idx, chambers[c].limit)
            for k in range(maxk, -1, -1):
                ni = i + k if lvl == UP else i
                nj = j + k if lvl == DOWN else j
                nl = [la, lb]
                nl[c] = flip(levels[c])
                nst = (ni, nj, nl[0], nl[1])
                nd = (d[0] + chambers[c].single_cost, d[1] + 1)
                if nd < dist.get(nst, inf):
                    dist[nst] = nd
                    parent[nst] = (st, ("single", c, lvl, k))
                    heapq.heappush(pq, (nd, next(seq), nst))

        # 两室联用：须水位相反且各自载船（k1,k2 >= 1）
        if la != lb:
            upc = 0 if la == UP else 1
            dnc = 1 - upc
            maxk1 = _max_take(up_lens, i, chambers[upc].limit)
            maxk2 = _max_take(down_lens, j, chambers[dnc].limit)
            for k1 in range(maxk1, 0, -1):
                for k2 in range(maxk2, 0, -1):
                    nst = (i + k1, j + k2, flip(la), flip(lb))
                    nd = (d[0] + combined_cost, d[1] + 1)
                    if nd < dist.get(nst, inf):
                        dist[nst] = nd
                        parent[nst] = (st, ("combined", upc, dnc, k1, k2))
                        heapq.heappush(pq, (nd, next(seq), nst))

    if goal is None:
        return None

    # 回溯生成闸次序列，并回放队列位置取出船号
    rev = []
    st = goal
    while st != start:
        prev, op = parent[st]
        rev.append(op)
        st = prev
    rev.reverse()

    lockages = []
    i = j = 0
    for op in rev:
        if op[0] == "single":
            _, c, lvl, k = op
            if lvl == UP:
                ids = [sid for sid, _ in up_ships[i:i + k]]
                i += k
            else:
                ids = [sid for sid, _ in down_ships[j:j + k]]
                j += k
            lockages.append({
                "mode": "single",
                "cost": chambers[c].single_cost,
                "ops": [{"chamber": chambers[c].id, "side": lvl, "ships": ids}],
            })
        else:
            _, upc, dnc, k1, k2 = op
            ids1 = [sid for sid, _ in up_ships[i:i + k1]]
            i += k1
            ids2 = [sid for sid, _ in down_ships[j:j + k2]]
            j += k2
            lockages.append({
                "mode": "combined",
                "cost": combined_cost,
                "ops": [
                    {"chamber": chambers[upc].id, "side": UP, "ships": ids1},
                    {"chamber": chambers[dnc].id, "side": DOWN, "ships": ids2},
                ],
            })

    for no, lk in enumerate(lockages, start=1):
        lk["no"] = no
    return lockages, dist[goal][0]


def stuck_ships(chambers: list[ChamberCfg],
                ships: list[tuple[str, float]]) -> list[str]:
    """列出长度超过任一闸室限长、永远无法通过的船（卡住的船）。"""
    max_limit = max(c.limit for c in chambers)
    return [sid for sid, ln in ships if ln > max_limit + _EPS]
