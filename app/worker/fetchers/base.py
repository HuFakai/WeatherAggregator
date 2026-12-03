from abc import ABC, abstractmethod
from typing import Dict, List, Tuple
import requests
from requests.adapters import HTTPAdapter

from app.core.key_manager import KeyManager
from app.models.weather import StandardDailyWeather


class BaseFetcher(ABC):
    """
    天气抓取器抽象基类
    定义了所有具体渠道抓取器 (Fetcher) 必须实现的接口，并提供 HTTP 连接池与 Key 轮转辅助方法
    """

    MAX_KEY_RETRIES: int = 5
    DEFAULT_TIMEOUT: int = 10

    def __init__(self, key_manager: KeyManager):
        """
        初始化 BaseFetcher

        参数:
            key_manager: Key 管理器实例，用于获取 API Key
        """
        self.key_manager = key_manager
        self.session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    def acquire_key_or_raise(self, channel_name: str) -> str:
        """
        从 KeyManager 获取一个可用 Key，无可用 Key 时抛出明确的异常
        """
        key_str = self.key_manager.get_key(channel_name)
        if not key_str:
            raise RuntimeError(f"No available keys for channel: {channel_name}")
        return key_str

    def parse_key_pair(self, channel_name: str, key_str: str, sep: str = "|") -> Tuple[str, str]:
        """
        解析由分隔符拼接的复合密钥 (如 host|key, appid|appsecret, ak|sk)
        """
        if not key_str or sep not in key_str:
            raise ValueError(f"[{channel_name}] Key 格式无效: 缺少分隔符 '{sep}'")
        left, right = key_str.split(sep, 1)
        return left.strip(), right.strip()

    @abstractmethod
    def fetch(self, city_code: str) -> Dict:
        """
        抽象方法: 抓取天气数据
        """
        pass

    @abstractmethod
    def normalize(self, raw_data: Dict) -> List[StandardDailyWeather]:
        """
        抽象方法: 标准化天气数据
        """
        pass
