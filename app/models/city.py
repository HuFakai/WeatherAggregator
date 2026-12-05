from __future__ import annotations

from typing import Dict, Optional

from pydantic import BaseModel, ConfigDict, Field


class CityMappingEntry(BaseModel):
    """第三方渠道城市映射条目"""

    id: Optional[str] = Field(default=None, description="第三方城市 ID")
    coords: Optional[str] = Field(default=None, description="经纬度坐标 (lng,lat)")

    model_config = ConfigDict(extra="allow")


class CityDocument(BaseModel):
    """MongoDB cities 集合文档模型"""

    id: str = Field(..., alias="_id", min_length=1, description="城市主键 (Adcode)")
    name: str = Field(..., min_length=1, description="城市名称")
    adcode: Optional[str] = Field(default=None, description="行政区划代码")
    province: Optional[str] = Field(default=None, description="所属省份")
    is_active: bool = Field(default=True, description="是否参与定时抓取")
    mappings: Dict[str, CityMappingEntry] = Field(default_factory=dict, description="各渠道城市映射")

    model_config = ConfigDict(populate_by_name=True)
