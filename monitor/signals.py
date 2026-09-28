"""在历史行情上跑一组定参策略，读出"最后一根 bar 上策略会做什么"

跟 utils.processing.run_backtrader 的区别：那边用 optstrategy 扫参数网格、
只取绩效指标；这边用 addstrategy 跑一组固定参数、要的是买卖动作本身。

用整段回测来判定信号是刻意的：策略的 next() 依赖 self.position，
只有把历史完整跑一遍，持仓状态才是对的，最后一根 bar 上的动作才等于
"当下该不该动手"。顺带得到天然去重 —— 买入信号出现后策略进入持仓态，
后续 bar 不会再发买入，只有状态翻转才会产生新动作。
"""

from typing import Dict, List, Type

import backtrader as bt
import pandas as pd

from strategy import BollRsiStrategy, MaCrossStrategy, MaStrategy
from strategy.base import BaseStrategy
from utils.feeds import FastPandasData

from .schemas import Overlay, SignalResult, TradePoint

# 页面侧 pages/1_Monitor.py 还存了一份同样的字典，两边都得加，
# 漏一个就是"页面上能选、跑起来报未知策略"
STRATEGIES: Dict[str, Type[BaseStrategy]] = {
    "Ma": MaStrategy,
    "MaCross": MaCrossStrategy,
    "BollRsi": BollRsiStrategy,
}

# 信号判定不关心仓位大小和收益，所以资金和股数不开放给用户配：
# 它们只要"配错了"就会以很难查的方式改变信号。具体见 _build_cerebro。
SIGNAL_STAKE = 100
SIGNAL_COMMISSION = 0.001
SIGNAL_MIN_CASH = 100000.0
# 本金相对"买一手最贵的那根 bar"的倍数，留足余量防止任何一次拒单
SIGNAL_CASH_HEADROOM = 10


class SignalRecorder(bt.Analyzer):
    """记录策略发出的每一笔委托，以及最后一根 bar 的指标快照

    analyzer 的 next() 每根 bar 都会被调用，所以最后一次调用拿到的
    就是最后一根 bar 的收盘价和指标值。
    """

    def start(self) -> None:
        self.trades: List[TradePoint] = []
        self.close = None
        self.bar_date = None
        self.context: Dict[str, float] = {}

    def next(self) -> None:
        data = self.strategy.datas[0]
        self.close = float(data.close[0])
        self.bar_date = data.datetime.date(0)
        try:
            self.context = self.strategy.signal_context()
        except IndexError:
            # minperiod 之前指标还没值；只有最后一根 bar 的取值用得上，跳过即可
            self.context = {}

    def notify_order(self, order: bt.OrderBase) -> None:
        # 一笔委托会依次收到 Submitted / Accepted / Completed 三次通知，只取第一次
        if order.status != order.Submitted:
            return
        self.trades.append(
            TradePoint(
                date=bt.num2date(order.created.dt).date().isoformat(),
                action="BUY" if order.isbuy() else "SELL",
                # created.price 是下单那根 bar 的收盘价（市价单在下一根 bar 开盘才成交）
                price=round(float(order.created.price), 3),
            )
        )

    def flush(self, broker: bt.BrokerBase) -> None:
        """补发券商通知队列里剩下的委托

        backtrader 的通知是"下一根 bar 开头才派发"的（cerebro._runnext 里先
        _brokernotify 再 strat._next），所以 run() 结束时，最后一根 bar 上刚下的
        委托还留在 broker.notifs 里，永远不会送到 analyzer。而"当下这根 bar 是不是
        买卖点"恰恰就是最后一根 bar —— 不补发就会把最新的信号误判成 NONE。

        队列里此刻只剩最后一根 bar 上下的委托：更早的委托在下一根 bar 开头已经派发过了。

        Args:
            broker (bt.BrokerBase): 刚跑完的 cerebro.broker
        """
        while (order := broker.get_notification()) is not None:
            self.notify_order(order)


def _build_cerebro(stock_df: pd.DataFrame, strategy: str, params: Dict) -> bt.Cerebro:
    """搭一个只跑一组定参的信号引擎

    资金和股数在这里定死而不开放配置，是因为配小了会以很难查的方式改变信号：
    买单被 broker 以 Margin 拒掉后持仓会一直停在 0，而 Ma / MaCross 的 next()
    都以 `not self.position` 为买入前提，于是每根 bar 都会重复发同一个买入信号，
    "只在状态翻转时通知"的去重逻辑就失效了。本金按窗口内最贵的一根 bar 放大
    若干倍，保证任何价位的标的都不会拒单。

    用 FixedSize 而不是 PercentSizer：两个策略的下单都是 self.buy() / self.sell()
    不带 size，会走 sizer。PercentSizer 在空仓时按可用现金的比例算股数
    （percents 默认 20%，AllInSizer 才是 100%），有持仓时一律返回 position.size
    （backtrader/sizers/percents_sizer.py:_getsizing）。两点都不合用：比例算出来的
    股数跟本金绑在一起，而这里的本金是为了"永不拒单"人为放大的，跟想买多少无关；
    它返回的还是浮点数（0.3 股，A 股没法成交），PercentSizerInt 那种取整版又会把
    不足一手算成 0，单子静默消失。FixedSize 给的是与价格无关的固定股数，
    信号只由策略和行情决定。
    """
    max_close = float(stock_df["close"].max())
    cash = max(SIGNAL_MIN_CASH, max_close * SIGNAL_STAKE * SIGNAL_CASH_HEADROOM)

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(FastPandasData(dataname=stock_df))
    cerebro.broker.setcash(cash)
    cerebro.broker.setcommission(commission=SIGNAL_COMMISSION)
    cerebro.addsizer(bt.sizers.FixedSize, stake=SIGNAL_STAKE)
    cerebro.addstrategy(STRATEGIES[strategy], **params)
    cerebro.addanalyzer(SignalRecorder, _name="recorder")
    return cerebro


def _overlays_of(strat: BaseStrategy) -> List[Overlay]:
    """策略要叠在行情图上的线

    两条钩子各管一类（见 strategy/base.py）：先日线均线、再策略自算的序列 ——
    charts/email_chart.py 按这个顺序给每条线分配颜色，顺序变了颜色就变。
    """
    overlays = [Overlay(label=label, period=period) for label, period in strat.overlay_periods()]
    overlays.extend(Overlay(label=label, values=dict(values)) for label, values in strat.overlay_series())
    return overlays


def detect_signal(stock_df: pd.DataFrame, strategy: str, params: Dict) -> SignalResult:
    """跑一遍完整历史，返回最后一根 bar 上的买卖信号

    Args:
        stock_df (pd.DataFrame): 已由 utils.data.to_backtrader_df 规范化的行情
        strategy (str): 策略名，见 STRATEGIES
        params (Dict): 策略参数

    Returns:
        SignalResult: 信号、信号价、指标快照与历史买卖点

    Raises:
        KeyError: 策略名不在 STRATEGIES 里
    """
    if strategy not in STRATEGIES:
        raise KeyError(f"未知策略 {strategy}，可选：{', '.join(STRATEGIES)}")

    cerebro = _build_cerebro(stock_df, strategy, params)
    strat = cerebro.run(maxcpus=1)[0]
    recorder: SignalRecorder = strat.analyzers.recorder
    # run() 之后还要补发最后一根 bar 上的委托通知，否则最新的信号会丢，见 SignalRecorder.flush
    recorder.flush(cerebro.broker)

    bars = len(stock_df)
    last_close = float(stock_df["close"].iloc[-1])
    close = recorder.close if recorder.close is not None else last_close
    prev_close = float(stock_df["close"].iloc[-2]) if bars > 1 else None

    # 信号 = 落在最后一根 bar 上的那笔委托。策略每根 bar 最多发一笔，
    # 所以命中即唯一。
    signal = "NONE"
    price = None
    bar_date = recorder.bar_date
    if bar_date is not None:
        isobar = bar_date.isoformat()
        for trade in reversed(recorder.trades):
            if trade.date == isobar:
                signal = trade.action
                price = trade.price
                break

    return SignalResult(
        signal=signal,
        bar_date=bar_date.isoformat() if bar_date else None,
        price=price,
        close=round(close, 3),
        change_pct=round((close - prev_close) / prev_close * 100, 2) if prev_close else None,
        position=int(strat.position.size),
        context={k: round(float(v), 3) for k, v in recorder.context.items()},
        overlays=_overlays_of(strat),
        trades=recorder.trades,
        bars=bars,
    )
