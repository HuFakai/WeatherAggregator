import re
from typing import Dict, Optional
from pymongo.database import Database

from app.core.db import get_db


class CityManager:
    """
    城市信息管理器
    负责城市信息的查询和解析 (Adcode <-> City Name)
    """

    def __init__(self, db: Database):
        self.db = db

    def resolve_city(self, identifier: str) -> Optional[Dict]:
        """
        解析城市信息，支持通过 Adcode 或 城市名称 查询城市详情
        """
        cleaned = (identifier or "").strip()
        if not cleaned:
            return None

        # 1. 首次查询：精确匹配 (不包含模糊查询,避免误匹配)
        query = {
            "$or": [
                {"_id": cleaned},
                {"name": cleaned},
                {"adcode": cleaned},
            ]
        }
        result = self.db.cities.find_one(query)
        if result:
            return result

        # 2. 重试机制：去除行政区划后缀后重试
        search_city_name = cleaned
        if len(search_city_name) >= 2:
            for suffix in ("市", "区", "县", "省"):
                if search_city_name.endswith(suffix):
                    search_city_name = search_city_name[:-1]
                    break

            if search_city_name != cleaned:
                result = self.db.cities.find_one({"name": search_city_name})
                if result:
                    return result

            # 2.2 前缀模糊查询 (转义正则元字符防止异常或 ReDoS)
            escaped = re.escape(search_city_name)
            return self.db.cities.find_one({"name": {"$regex": f"^{escaped}"}})

        return None


city_manager = CityManager(get_db())
