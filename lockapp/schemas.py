"""请求/响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

Side = Literal["up", "down"]


class ChamberIn(BaseModel):
    id: str = Field(min_length=1, description="闸室编号，如 A / B")
    level: Side = Field(description="当前水位所在侧：up=上游，down=下游")
    length_limit: float = Field(gt=0, description="限长：单闸次总船长上限")
    single_cost: float = Field(ge=0, description="单用耗水量")


class ConfigIn(BaseModel):
    chambers: list[ChamberIn] = Field(
        min_length=2, max_length=2, description="两个闸室的参数")
    combined_cost: float = Field(
        ge=0, description="两室联用的总耗水量")

    @model_validator(mode="after")
    def _distinct_ids(self):
        if self.chambers[0].id == self.chambers[1].id:
            raise ValueError("两个闸室编号不能相同")
        return self


class ShipIn(BaseModel):
    ship_id: str = Field(min_length=1, description="船号")
    side: Side = Field(description="候闸侧：up=上游，down=下游")
    length: float = Field(gt=0, description="船长")


class ReportIn(BaseModel):
    lockage_no: int = Field(ge=1, description="闸次号")
    chamber_id: str = Field(min_length=1, description="回报的闸室")


class WithdrawIn(BaseModel):
    ship_id: str = Field(min_length=1, description="要撤走的船号")
