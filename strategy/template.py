"""策略模板。日常新增策略请在「策略管理」新建或复制。

如需复用本例，将下面的类复制到页面，将类名改成 Strategy，省略 import。
页面提供 bt、BaseStrategy 及下方类型注解，编码和参数范围由页面单独维护。

不用自己实现的钩子：``notify_order`` / ``notify_trade`` / ``stop`` / ``log`` 都由
BaseStrategy 提供了。特别是不用再写 ``self.order = None`` —— 成交、取消、拒单三种
情况下基类都会帮你把挂起委托清掉。

图上要叠什么线也是可选的，两个钩子各管一类：

- ``overlay_periods()``：日线均线，只要给个周期，图表层自己按 close 现算
- ``overlay_series()``：策略自己算出来的序列，按日期交上去。**策略判信号用的是自己
  聚合/计算出来的值时，必须走这个**（见 strategy/boll_rsi.py 的周布林带）—— 让
  图表层拿 ``overlay_periods`` 重新实现一遍必然和策略那份发散
"""

from typing import Dict, List, Tuple

import backtrader as bt

from .base import BaseStrategy


class TemplateStrategy(BaseStrategy):
    """策略骨架：单均线择时 + 邮件/图表展示钩子

    _name 仅作策略日志标识。
    """

    _name = "Template"
    # 只声明本策略自己的参数：父类的 params 会被自动合并进来，
    # printlog 已经在 BaseStrategy 里定义过，这里不用再写一遍
    params = (("maperiod", 15),)

    def __init__(self) -> None:
        super().__init__()
        # line 是游标式的，[0] 指当前 bar，所以这里绑一次就够
        self.dataclose = self.datas[0].close
        # 挂起委托：市价单下一根 bar 才成交，靠它避免同一根 bar 重复下单
        self.order = None
        # 指标在 __init__ 里声明，backtrader 自己排序计算
        self.ma = bt.indicators.SMA(self.datas[0], period=self.params.maperiod)

    def next(self) -> None:
        """每根 bar 调用一次；指标就绪前走的是 prenext()，这里读不到指标值"""
        if self.order:
            return

        if not self.position:
            # 空仓：站上均线就开多（股数由 sizer 定，市价单下一根 bar 成交）
            if self.dataclose[0] > self.ma[0]:
                self.order = self.buy()
        elif self.dataclose[0] < self.ma[0]:
            # 持仓：跌破均线就清仓
            self.order = self.sell()

    def signal_context(self) -> Dict[str, float]:
        """定时监控邮件里展示的信号依据：{展示名: 数值}

        不实现也能跑，只是邮件里没有指标快照。指标就绪前的 IndexError
        由调用方（monitor/signals.py）吞掉。
        """
        return {"收盘价": round(self.dataclose[0], 3), f"MA{self.params.maperiod}": round(self.ma[0], 3)}

    def overlay_periods(self) -> List[Tuple[str, int]]:
        """行情图上叠加的日线均线：[(图例名, 周期)]

        不实现就只画裸 K 线。图是按 close 现算 rolling(period).mean() 的
        （charts/email_chart.py 和 charts/stock.py），周期要和上面用的指标一致。
        图例名走 utils/labels.OVERLAY_LABELS 映射成中文，没收录的原样显示。
        """
        return [(f"MA{self.params.maperiod}", self.params.maperiod)]

    def overlay_series(self) -> List[Tuple[str, Dict[str, float]]]:
        """策略自己算出来的叠加线：[(图例名, {ISO 日期: 值})]

        overlay_periods() 表达不了的东西放这里。本模板没有这类线，所以不实现；
        需要时照下面写 —— 关键是**值要和判信号用的是同一个数**：

            self._bands["My line"] = {}
            # 每根 bar 上：self._bands["My line"][date.isoformat()] = round(value, 3)
            return [(label, dict(values)) for label, values in self._bands.items()]

        三条约定（详见 strategy/base.py 的 docstring）：取整到 3 位、没值就不放键、
        图例名必须是 ASCII。
        """
        return []
