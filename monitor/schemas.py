"""定时监控的配置模型与执行结果模型

刻意不放 pandas / 回测对象：这些模型要能直接序列化进 SQLite 和 Streamlit 表格。
"""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from utils.schemas import AkshareParams


class SmtpConfig(BaseModel):
    """SMTP 发信配置

    发信账号是全局的（一个进程只需要一个发件身份），收件地址默认也是全局的，
    但每个任务可以用 JobConfig.recipients 覆盖它 —— 见 resolve_recipients。
    """

    host: str = ""
    port: int = 465
    use_ssl: bool = True
    username: str = ""
    password: str = ""
    sender: str = ""
    # 默认收件人：任务没单独配收件人时用这一份
    recipients: List[str] = Field(default_factory=list)

    @property
    def from_addr(self) -> str:
        """发件地址，未单独配置时退回登录用户名"""
        return self.sender or self.username

    @property
    def server_ready(self) -> bool:
        """发信服务器侧是否就绪。收件人不算在内：它可能由任务提供"""
        return bool(self.host and self.from_addr)

    @property
    def is_ready(self) -> bool:
        """整套全局配置是否齐全，用于页面上的"能不能直接发测试邮件"判断"""
        return self.server_ready and bool(self.recipients)


class JobConfig(BaseModel):
    """一个定时监控任务

    一个任务 = 固定股票 + 固定策略参数 + 一条 cron。
    跟回测页的区别：回测页在参数网格上做寻优，这里只跑一组定参，
    因为要判断的是"当下该不该动手"，不是一个参数区间。
    """

    id: Optional[int] = None
    name: str
    enabled: bool = True
    symbol: str
    period: str = "daily"
    adjust: str = "qfq"
    strategy: str = "Ma"
    strategy_version: int = 1
    params: Dict[str, Any] = Field(default_factory=dict)
    # 5 段式 cron（分 时 日 月 周），按 Asia/Shanghai 解释。
    # 默认与 pages/1_Monitor.py 的 DEFAULT_CRON 一致：工作日 18:05，也就是当天日K（17:30）
    # 和复权因子（18:00）**都入库之后**。不能提前到盘中 —— baostock 盘中只给到前一个交易日
    # 的 bar（实测交易日 13:39 取日线，最后一根还是昨天），那样判出来的信号会慢一天。
    cron: str = "5 18 * * 1-5"
    # signal: 只有出现新买卖信号才发信；always: 每次执行都发（日报）
    notify_mode: Literal["signal", "always"] = "signal"
    # 该任务的收件地址。为空时回退到 SmtpConfig.recipients（全局默认收件人），
    # 这样既能把不同股票的通知发给不同的人，老任务也不必逐个补配置。
    recipients: List[str] = Field(default_factory=list)
    # 喂给回测的历史长度。太短指标不充分，太长每次拉数据变慢。
    # 资金和股数不在这里：信号判定只关心持仓是否为空，不关心仓位多大，
    # 而配错了会影响信号，所以定死在 signals.py 里。见该模块的 _build_cerebro。
    lookback_days: int = 500

    def to_akshare(self, start_date: str, end_date: str) -> AkshareParams:
        """拼出这一次执行要用的取数参数

        方法名和 AkshareParams 一样是遗留的（取数早就不走 akshare 了，见 utils/schemas.py
        那段说明），改名的代价是牵动调用方和测试，为一个内部名字不划算。
        """
        return AkshareParams(
            symbol=self.symbol,
            period=self.period,
            start_date=start_date,
            end_date=end_date,
            adjust=self.adjust,
        )


class Overlay(BaseModel):
    """行情图上要叠加的一条线

    两种来源，**恰给其一**（见 _exactly_one_source）：
    - period: 日线均线，图表层拿 close 现算 rolling(period).mean()
    - values: 策略自己算出来的序列 {ISO 日期: 值}，图表层按日期取值。日期字符串和
      TradePoint.date 是同一种形状；策略自算的周布林带就是这一类（见
      strategy/base.py 的 overlay_series）。取不到某个日期 = 该日无值
    """

    label: str
    period: Optional[int] = None
    values: Optional[Dict[str, float]] = None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "Overlay":
        """两个都给：图表层不知道该听谁的；都不给：会在 pandas 里以 rolling(None)
        炸掉，报错指不回这里"""
        if (self.period is None) == (self.values is None):
            raise ValueError(f"Overlay {self.label!r} 的 period 与 values 必须恰好给一个")
        return self


class TradePoint(BaseModel):
    """策略历史上的一次买卖动作"""

    date: str
    action: Literal["BUY", "SELL"]
    price: float


class SignalResult(BaseModel):
    """一次信号判定的结果"""

    # 最后一根 bar 上策略的动作，NONE 表示维持现状、不动手
    signal: Literal["BUY", "SELL", "NONE"] = "NONE"
    bar_date: Optional[str] = None
    # 信号价 = 触发信号那根 bar 的收盘价。backtrader 的市价单在下一根 bar
    # 开盘才成交，所以这是"判断依据价"，实盘成交价会落在次日开盘附近
    price: Optional[float] = None
    close: float = 0.0
    change_pct: Optional[float] = None
    # 期末持仓股数，非 0 表示当前处于持仓状态
    position: int = 0
    # 指标快照，说明信号依据
    context: Dict[str, float] = Field(default_factory=dict)
    overlays: List[Overlay] = Field(default_factory=list)
    # 全部历史买卖点，用于在图上标出
    trades: List[TradePoint] = Field(default_factory=list)
    bars: int = 0


class RunRecord(BaseModel):
    """一次任务的执行记录"""

    id: Optional[int] = None
    job_id: int
    job_name: str
    started_at: str
    finished_at: Optional[str] = None
    status: Literal["ok", "error"] = "ok"
    signal: Optional[str] = None
    bar_date: Optional[str] = None
    price: Optional[float] = None
    notified: bool = False
    message: str = ""
