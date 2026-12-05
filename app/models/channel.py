from __future__ import annotations

import re
from typing import List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

ChannelKeyStatus = Literal["active", "disabled"]
VALID_CHANNEL_KEY_STATUSES: tuple[str, ...] = ("active", "disabled")


class ChannelKeyEntry(BaseModel):
    """渠道 API Key 池条目模型"""

    key: str = Field(..., min_length=1, description="第三方 API Key")
    daily_limit: int = Field(default=2000, ge=0, description="每日配额上限")
    status: ChannelKeyStatus = Field(default="active", description="Key 状态")
    desc: str = Field(default="", description="Key 描述")


class ChannelConfigDocument(BaseModel):
    """MongoDB channel_configs 集合文档模型"""

    id: str = Field(..., alias="_id", min_length=1, description="渠道唯一标识")
    name: str = Field(default="", description="渠道展示名称")
    cron: Optional[Union[str, List[str]]] = Field(default=None, description="Cron 调度表达式")
    is_active: bool = Field(default=True, description="是否启用调度")
    wait_min: float = Field(default=1.0, ge=0, description="防风控最小随机延时 (秒)")
    wait_max: float = Field(default=3.0, ge=0, description="防风控最大随机延时 (秒)")
    keys_pool: List[ChannelKeyEntry] = Field(default_factory=list, description="渠道 Key 池")

    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="after")
    def validate_schedule_and_delays(self) -> "ChannelConfigDocument":
        if self.wait_min > self.wait_max:
            raise ValueError("wait_min 不能大于 wait_max")

        if self.cron is not None:
            from app.worker.scheduler import parse_cron_expr

            if isinstance(self.cron, str):
                cron_list = [s.strip() for s in re.split(r"[,\n]+", self.cron) if s.strip()]
            else:
                cron_list = [s.strip() for s in self.cron if isinstance(s, str) and s.strip()]
            for expr in cron_list:
                parse_cron_expr(expr)

        return self
