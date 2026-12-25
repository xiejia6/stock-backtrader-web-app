import datetime
from typing import Any, Dict

from pydantic import BaseModel


class AkshareParams(BaseModel):
    """AkshareParams 模型

    字段名沿用 akshare 的 stock_zh_a_hist 形参名（period / adjust / timeout…）。
    取数早年确实走 akshare，后来改成直连东财 kline，现在换成 baostock
    （见 utils/data.py），名字一路没跟着改：任务配置、回测记录和测试里存的都是
    这几个键，为一个内部实现改名不划算。

    三种 period：daily / weekly / monthly；三种 adjust：qfq 前复权 / hfq 后复权 /
    "" 不复权。
    """

    symbol: str
    period: str
    start_date: str
    end_date: str
    adjust: str
    # 超时（秒），用来给 baostock 那条进程级 socket 设上超时。传 None 就是**不设**，
    # 而 baostock 自己建 socket 时不带超时 —— 它收包是 `while True: recv(8192)`，
    # 对端断开时 recv 返回空字节也不会退出，会把调用线程永久钉住
    # （在页面里是浏览器会话，在定时任务里是 APScheduler 的工作线程）。
    timeout: float = 10.0


class BacktraderParams(BaseModel):
    """BacktraderParams 模型

    full_position 对应侧边栏的「详细模式」开关（关闭时是它）：为 True 时按可用资金
    全仓买入，commission_fee 与 stake 都被忽略（侧边栏压根不渲染那几个框、直接填 0），
    start_cash 也只是个下限 —— run_backtrader 会按行情把它抬到"买得起一手"之上，
    免得本金反过来决定有没有成交（见 utils/processing.full_position_cash）。

    这个字段必须进模型，不能只当成一个页面状态：run_backtrader 是 @st.cache_data
    包起来的，它的缓存键来自 model_hash_func，读不到的字段就等于没参与计算 ——
    切了开关却端出上一种模式的结果。
    """

    start_date: datetime.date
    end_date: datetime.date
    start_cash: float
    commission_fee: float
    stake: int
    full_position: bool = False


class StrategyBase(BaseModel):
    """策略基础模型"""

    name: str
    version: int = 1
    source: str | None = None
    params: Dict[str, Any]
