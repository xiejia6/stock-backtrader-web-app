import datetime
from typing import Any, Dict

from pydantic import BaseModel


class AkshareParams(BaseModel):
    """AkshareParams 模型

    字段名沿用 akshare 的 stock_zh_a_hist 形参名（period / adjust / timeout…）。
    取数已经改成直连东财接口了（见 utils/data.py），名字没跟着改：任务配置、回测记录
    和测试里存的都是这几个键，为一个内部实现改名不划算。
    """

    symbol: str
    period: str
    start_date: str
    end_date: str
    adjust: str
    # 单次请求超时（秒），直接传给 requests.get。传 None 的话 requests 会
    # **一直等下去**，一个卡住的连接就能把调用线程永久钉住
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
