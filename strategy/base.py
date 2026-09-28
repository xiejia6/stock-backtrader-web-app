from typing import Dict, List, Optional, Tuple

import backtrader as bt

from utils.logs import logger


class BaseStrategy(bt.Strategy):
    """base strategy"""

    _name = "base"
    params = (("printlog", False),)

    def signal_context(self) -> Dict[str, float]:
        """当前 bar 上用于判断买卖的指标值

        只读展示用途：定时监控会把返回值拼进邮件正文，说明信号依据。
        必须在指标就绪后调用（minperiod 之前取不到值）。

        Returns:
            Dict[str, float]: {展示名: 数值}，默认无
        """
        return {}

    def overlay_periods(self) -> List[Tuple[str, int]]:
        """需要在行情图上叠加的均线

        Returns:
            List[Tuple[str, int]]: [(图例名, 周期)]，默认无
        """
        return []

    def overlay_series(self) -> List[Tuple[str, Dict[str, float]]]:
        """策略自己算出来的叠加线：[(图例名, {ISO 日期: 值})]

        和 overlay_periods() 的分工：那个只能表达"按周期对 close 现算日线均线"，
        表达不了策略自算的序列（BollRsi 的周布林带 —— ISO 周边界、当周用当前 bar 的
        收盘价代表，只有策略那一份实现）。这里把策略**实际用来判信号**的那条线原样
        交出去，图表层不再自己聚合一遍，两处才不会慢慢发散。

        约定：
        - 值就是判信号用的那个数（写入前已取整到 3 位，和 signal_context 同口径）
        - 某天没有值就不放这个键（样本没攒够 / 那天在回测窗口之外），调用方按
          "取不到 = 无值"处理，不要塞 None
        - **图例名必须是 ASCII**：邮件图是 matplotlib 画的，容器里没有中文字体
          （见 charts/email_chart.py 的模块说明），中文会渲染成方块

        Returns:
            List[Tuple[str, Dict[str, float]]]: [(图例名, {日期: 值})]，默认无
        """
        return []

    def log(self, txt: str, dt: Optional[bt.datetime.date] = None, doprint: bool = False) -> None:
        """Logging function for this strategy"""
        if self.params.printlog or doprint:
            dt = dt or self.datas[0].datetime.date(0)
            logger.info("%s, %s" % (dt.isoformat(), txt))

    def notify_order(self, order: bt.OrderBase) -> None:
        if order.status in [order.Submitted, order.Accepted]:
            # Buy/Sell order submitted/accepted to/by broker - Nothing to do
            return

        # Check if an order has been completed
        # Attention: broker could reject order if not enough cash
        if order.status in [order.Completed]:
            if order.isbuy():
                self.log(
                    "BUY EXECUTED, Price: %.2f, Cost: %.2f, Comm %.2f"
                    % (order.executed.price, order.executed.value, order.executed.comm)
                )

                self.buyprice = order.executed.price
                self.buycomm = order.executed.comm
            else:  # Sell
                self.log(
                    "SELL EXECUTED, Price: %.2f, Cost: %.2f, Comm %.2f"
                    % (order.executed.price, order.executed.value, order.executed.comm)
                )

            self.bar_executed = len(self)

        elif order.status in [order.Canceled, order.Margin, order.Rejected]:
            self.log("Order Canceled/Margin/Rejected")

        # Write down: no pending order
        self.order = None

    def notify_trade(self, trade: bt.Trade) -> None:
        if not trade.isclosed:
            return

        self.log("OPERATION PROFIT, GROSS %.2f, NET %.2f" % (trade.pnl, trade.pnlcomm))

    def next(self) -> None:
        pass

    def stop(self) -> None:
        params = [f"{k}_{v}" for k, v in self.params._getkwargs().items() if k != "printlog"]
        self.log(
            "(%s %s) Ending Value %.2f" % (self._name, " ".join(params), self.broker.getvalue()),
            doprint=True,
        )
