import datetime
from typing import Any, Dict

from pydantic import BaseModel


class AkshareParams(BaseModel):
    """AkshareParams 模型

    字段名必须与 akshare 的 stock_zh_a_hist 形参一一对应：调用方是
    `ak.stock_zh_a_hist(**ak_params.model_dump())`（见 utils/data.py）。
    """

    symbol: str
    period: str
    start_date: str
    end_date: str
    adjust: str
    # 单次请求超时（秒）。akshare 自己的默认值是 None，而 requests 收到
    # timeout=None 会**一直等下去**，一个卡住的连接就能把调用线程永久钉住
    # （在页面里是浏览器会话，在定时任务里是 APScheduler 的工作线程）。
    timeout: float = 10.0


class BacktraderParams(BaseModel):
    """BacktraderParams 模型"""

    start_date: datetime.date
    end_date: datetime.date
    start_cash: float
    commission_fee: float
    stake: int


class StrategyBase(BaseModel):
    """策略基础模型"""

    name: str
    params: Dict[str, Any]
