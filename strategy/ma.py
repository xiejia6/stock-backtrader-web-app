"""单均线策略：收盘价在均线上方持有多头，跌破均线清仓

和 MaCrossStrategy 的区别：这里比的是"价格与均线的位置关系"（水平比较，站上就买），
不是"两条均线的交叉事件"，所以同一根 bar 上只会得出一个方向。
"""

from typing import Dict, List, Tuple

import backtrader as bt

from .base import BaseStrategy


class MaStrategy(BaseStrategy):
    """Ma strategy"""

    # 策略标识，同时是三个地方的键：config/strategy.yaml 的参数区间、
    # utils/labels.py 的 STRATEGY_LABELS 中文名、定时监控的 STRATEGIES 字典。
    # 类名必须是 f"{_name}Strategy" —— utils/processing.py 是按这个约定
    # getattr(__import__("strategy"), ...) 取类的。新增策略见 strategy/template.py
    _name = "Ma"

    # 策略参数。backtrader 会把子类与父类的 params 合并（metabase.MetaParams._derive），
    # 所以 printlog 其实是从 BaseStrategy 继承来的，这里重复声明只是为了让
    # pages/1_Monitor.py 的参数表单一眼看到全部参数，删掉不影响运行
    params = (
        ("maperiod", 15),
        ("printlog", False),
    )

    def __init__(self) -> None:
        super().__init__()

        # 把 datas[0] 的 close 存成属性。line 是游标式的：self.dataclose[0] 永远是
        # 当前 bar，所以 __init__ 里绑一次就够，不用每根 bar 重新取
        self.dataclose = self.datas[0].close

        # 挂起中的委托。市价单要等下一根 bar 开盘才成交，notify_order 也不是立刻
        # 回调，所以得自己记着这笔单子，否则同一根 bar 会重复下单
        self.order = None

        # 下面两个是 backtrader quickstart 的遗留字段：本文件只写不读，真正赋值
        # 发生在 BaseStrategy.notify_order() 的成交分支里，留着给自定义逻辑用
        self.buyprice = None
        self.buycomm = None

        # 指标在 __init__ 里声明即可，backtrader 会自己按依赖关系排序计算，不用手动
        # 调用。显式传 self.datas[0]：不传默认也是第 0 个数据源，但显式写出来才能和
        # next() 里 self.buy() 的目标对上（buy 不传 data 时默认同样作用于 datas[0]）
        self.sma = bt.indicators.SMA(self.datas[0], period=self.params.maperiod)

    def signal_context(self) -> Dict[str, float]:
        """定时监控邮件里展示的信号依据：{展示名: 数值}

        monitor/signals.py 的 SignalRecorder 每根 bar 调一次，只有最后一根 bar 的
        取值会被用上。指标就绪前 sma[0] 会抛 IndexError，调用方已经吞掉了这个异常。
        """
        return {f"MA{self.params.maperiod}": round(self.sma[0], 3)}

    def overlay_periods(self) -> List[Tuple[str, int]]:
        """行情图上叠加的均线：[(图例名, 周期)]

        注意 charts/email_chart.py 是拿 close 现算 rolling(period).mean() 的，
        并不复用策略里的指标对象，所以周期要和上面 SMA 的周期保持一致，
        否则图上这条线和策略判信号用的那条不是同一条。
        """
        return [(f"MA{self.params.maperiod}", self.params.maperiod)]

    def next(self) -> None:
        """每根 bar 走一次。指标就绪前走的是 prenext()，进不来这里 ——
        SMA(15) 意味着前 14 根 bar 读不到 sma[0]，也就完全不交易"""

        # log() 内部才判断 printlog，但 f-string 由调用方先求值，每根 bar 都会白拼一次
        if self.params.printlog:
            self.log(f"Close, {self.dataclose[0]:.2f}")

        # 有挂起委托就直接跳过这一根 bar：等 BaseStrategy.notify_order() 在成交/
        # 取消/拒单时把 self.order 置回 None。少了这个判断，同一根 bar 会反复下买单
        if self.order:
            return

        # self.position 是 datas[0] 上的持仓（由 broker 维护），size 为 0 时布尔值为 False
        if not self.position:
            # 空仓：收盘价站上均线就开多。self.buy() 全部走默认参数 —— 股数由
            # sizer（FixedSize/stake）决定，类型是市价单，下一根 bar 开盘才成交
            if self.dataclose[0] > self.sma[0]:
                self.log(f"BUY CREATE, {self.dataclose[0]:.2f}")
                # 记下这笔委托，交给下一轮 next() 顶部的 if self.order 拦住重复下单
                self.order = self.buy()
        else:
            # 持仓：跌破均线就清仓，同样记下委托
            if self.dataclose[0] < self.sma[0]:
                self.log(f"SELL CREATE, {self.dataclose[0]:.2f}")
                self.order = self.sell()
