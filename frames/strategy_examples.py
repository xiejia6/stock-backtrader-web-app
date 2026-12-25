"""供在线编辑器和编制指南使用的完整策略，示例由真实脚本执行器测试。"""

TEMPLATE = """class Strategy(BaseStrategy):
    params = (("period", 15),)

    def __init__(self):
        self.order = None
        self.ma = bt.ind.SMA(self.data.close, period=self.p.period)

    def next(self):
        if self.order:
            return
        if not self.position and self.data.close[0] > self.ma[0]:
            self.order = self.buy()
        elif self.position and self.data.close[0] < self.ma[0]:
            self.order = self.close()
"""


CROSS = """class Strategy(BaseStrategy):
    params = (("fast", 5), ("slow", 20))

    def __init__(self):
        self.order = None
        self.fast_ma = bt.ind.SMA(self.data.close, period=self.p.fast)
        self.slow_ma = bt.ind.SMA(self.data.close, period=self.p.slow)
        self.cross = bt.ind.CrossOver(self.fast_ma, self.slow_ma)
        self.fast_values = {}

    def next(self):
        # 先记录画图用的值。有挂单时也要保留这根 K 线的记录。
        day = self.data.datetime.date(0).isoformat()
        self.fast_values[day] = round(self.fast_ma[0], 3)
        if self.order:
            return
        if not self.position and self.cross[0] > 0:
            self.order = self.buy()
        elif self.position and self.cross[0] < 0:
            self.order = self.close()

    def signal_context(self):
        if len(self) < max(self.p.fast, self.p.slow):
            return {}
        return {"快线": self.fast_ma[0], "慢线": self.slow_ma[0]}

    def overlay_periods(self):
        return [("Slow MA", self.p.slow)]

    def overlay_series(self):
        return [("Fast MA", self.fast_values)]
"""

FIXED = """class Strategy(BaseStrategy):
    def next(self):
        if len(self) < 2:
            return
        if not self.position and self.data.close[0] > self.data.high[-1]:
            self.buy()
        elif self.position and self.data.close[0] < self.data.low[-1]:
            self.close()
"""
