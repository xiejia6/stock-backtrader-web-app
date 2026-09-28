"""周布林带 + RSI 择时：跌破周布林带下轨时抄底，涨破中轨时离场

买入：收盘价 < 周布林带下轨 且 RSI < rsi_threshold
卖出：收盘价 > 周布林带中轨

三个取舍值得写下来，改之前先看一眼：

1. **"周"是策略自己聚合出来的**。策略只吃 datas[0] 一条数据源；backtrader 的多周期
   要靠 cerebro.resampledata 再挂一条 feed，那得改 utils/processing.py 和
   monitor/signals.py 两处的建仓逻辑，会波及所有策略。这里改成在 next() 里按 ISO 周
   自己聚合，日线喂进来就是周线。
   → 数据周期保持 **日线** 即可，别选月线（那会退化成"每根 bar 自成一个周期"）。

2. **布林带用"没走完的当周"**。窗口里最后一个值是当前 bar 的收盘价，另外 bb_period-1
   个是已走完各周的周收盘价。跟通达信/同花顺里周线布林带的取法一致 —— 若只用走完的周，
   在一个整周结束之前带子都是上周的，当周永远碰不到下轨，信号会晚一周。

3. **RSI 按数据源周期（日线）算**。需求里"周"只限定布林带。想改成周线，把 self.rsi
   换成 _week_closes 上现算的值即可。

4. **prenext 也要推进周线状态**。_update_weekly() 必须在**每根** bar 上跑，包括
   RSI 的预热期 —— RSI(14) 的 minperiod 实际是 15，前 14 根 bar 走的是 prenext()。
   漏掉那 14 根会把头两个 ISO 周的周界丢掉（第一次 next() 落在第 3 周的第一根，被
   当成"第一周"、不 append），带子整体晚 14 根 bar 才出现。更难查的是它让"带子从
   哪根开始有值"取决于 rsi_period：改 RSI 周期会顺带把布林带的起点挪走。

**别再加 ADX 过滤器**（比如"ADX < 20 才算横盘"）—— 试过，它和买入条件在结构上打架：
能砸穿下轨、把 RSI 打到 30 以下的那个动作，本身就是一次强方向性移动，会把 ADX 顶上去。
三年日线上实测：破下轨 27 根 bar、RSI<30 有 11 根、两者同时成立 9 根，加上 ADX<20 只剩
2 根；而且破下轨的那些 bar 上 ADX 中位数是 23.4，本来就过不了 20 这条线。最难受的是崩盘
那种最想抄的场合：收盘价比下轨低 9%、RSI 只有 10，ADX 却有 43.6，信号被挡得死死的。
"""

from collections import deque
from math import sqrt
from typing import Dict, List, Optional, Tuple

import backtrader as bt

from .base import BaseStrategy

# 图上叠的两条线的图例名。**必须是 ASCII**：邮件图由 matplotlib 画，容器里没有中文
# 字体（见 charts/email_chart.py 的模块说明），中文会渲染成方块。中文说法另有一套
# （signal_context 里的「周布林中轨 / 周布林下轨」），那份只进邮件正文的 HTML 表格。
LABEL_BB_MID = "BB mid"
LABEL_BB_LOW = "BB low"


class BollRsiStrategy(BaseStrategy):
    """BollRsi strategy - 周布林带抄底"""

    # 策略标识，同时是 config/strategy.yaml、utils/labels.py 的 STRATEGY_LABELS、
    # 以及页面/监控两处 STRATEGIES 字典的键，类名必须是 f"{_name}Strategy"
    _name = "BollRsi"

    # 参数全部是整数：pages/1_Monitor.py 的参数表单一律 int(st.number_input(...))，
    # 这里冒出个 float 参数，监控页建任务时会被静默截断
    params = (
        ("bb_period", 20),
        ("bb_devfactor", 2),
        ("rsi_period", 14),
        ("rsi_threshold", 30),
        ("printlog", False),
    )

    def __init__(self) -> None:
        super().__init__()
        self.dataclose = self.datas[0].close

        # 挂起委托。市价单下一根 bar 才成交，靠它避免同一根 bar 重复下单
        self.order = None

        # backtrader quickstart 的遗留字段：本文件只写不读，赋值在基类 notify_order 里
        self.buyprice = None
        self.buycomm = None

        # safediv 必须开：连续上涨 14 根（一个下跌日都没有）会让 RSI 内部的
        # maup / madown 变成 n/0 抛 ZeroDivisionError，而且炸在指标预计算阶段，
        # 整个回测或整次监控任务一起挂掉。开启后无下跌日时 RSI 记 100
        self.rsi = bt.indicators.RSI(self.datas[0], period=self.params.rsi_period, safediv=True)

        # 周线聚合状态。_week 是当前 bar 所属的 ISO (年, 周)，_week_closes 存已走完
        # 各周的收盘价；maxlen 只留 bb_period 根，再往前的窗口用不上
        self._week: Optional[Tuple[int, int]] = None
        self._week_closes: deque = deque(maxlen=self.params.bb_period)

        # 当周窗口算出来的中轨/下轨。周线样本没攒够时是 None，next() 据此不交易
        self._bb_mid: Optional[float] = None
        self._bb_bot: Optional[float] = None

        # 图上要叠的两条线：{ISO 日期: 值}。判信号用的是上面那两个数，这里只是把
        # **同样的数**按日期留一份给图表层（邮件图和回测页 K 线都按日期取）。
        # 只在带子算得出来的时候记，样本不够的那些 bar 直接不进字典 —— 缺键即"该日
        # 无值"，图表那边据此把线断开
        self._bands: Dict[str, Dict[str, float]] = {LABEL_BB_MID: {}, LABEL_BB_LOW: {}}

    def _update_weekly(self) -> None:
        """把数据源聚合到周线，并重算当周的布林带（中轨 / 下轨）

        必须在**每根** bar 上跑，包括有挂单、指标没攒够的那些 —— 漏掉任何一次周界，
        后面认的"周"就全错位了。所以它既在 next() 里（排在挂单判断之前），也在
        prenext() 里。对同一根 bar 重复调用是幂等的：周界只在 week 变化时记一次。
        """
        date = self.datas[0].datetime.date(0)
        iso = date.isocalendar()
        week = (iso[0], iso[1])

        if self._week is None:
            self._week = week
        elif week != self._week:
            # 这根 bar 属于新的一周 → 上一根 bar 就是上周的收盘价
            self._week_closes.append(self.dataclose[-1])
            self._week = week

        if len(self._week_closes) < self.params.bb_period - 1:
            # 样本不够。置空而不是留上一根 bar 的旧值：旧带子对当周毫无意义
            self._bb_mid = self._bb_bot = None
            return

        # 已走完的 bb_period-1 周 + 当周（用当前收盘价代表），合起来正好 bb_period 个样本
        window = list(self._week_closes)[-(self.params.bb_period - 1) :] + [self.dataclose[0]]
        mean = sum(window) / len(window)
        # 总体标准差（除以 n），和 backtrader 的 StdDev、各行情软件的布林带同口径
        std = sqrt(sum((close - mean) ** 2 for close in window) / len(window))

        self._bb_mid = mean
        self._bb_bot = mean - self.params.bb_devfactor * std

        # 图上的两条线：判信号用的是上面那两个数，这里只是按日期留一份。
        # 取整到 3 位，好让图上的线和邮件正文表格里的「周布林中轨」是同一个数
        # （signal_context 也是 round(...,3)），不会是"表格 9.9、图上 9.8998"
        key = date.isoformat()
        self._bands[LABEL_BB_MID][key] = round(self._bb_mid, 3)
        self._bands[LABEL_BB_LOW][key] = round(self._bb_bot, 3)

    def prenext(self) -> None:
        """指标预热期也推进周线状态

        RSI(14) 的 minperiod 是 15，所以前 14 根 bar 走的是这里而不是 next()。
        _update_weekly 必须在每根 bar 上跑：只在 next() 里跑的话，第一次调用落在
        第 3 周的第一根 bar 上，那根被当成"第一周"、不 append，头两个 ISO 周的周界
        就丢了 —— 带子晚 14 根 bar 才出现。更难查的是它让"带子什么时候出现"取决于
        rsi_period：调 RSI 周期会顺带把布林带的起点挪走。

        这里不能直接调 next()：预热期读 rsi[0] 会 IndexError（正是走 prenext 的原因）。
        _update_weekly 只读 close，提前跑没有副作用。
        """
        self._update_weekly()

    def next(self) -> None:
        """每根 bar 走一次。指标就绪前走的是 prenext()，进不来这里 ——
        RSI(14) 意味着前 14 根 bar 读不到 rsi[0]，也就完全不交易"""

        if self.params.printlog:
            self.log(f"Close, {self.dataclose[0]:.2f}")

        # 周线状态先推进，再判断挂单，见 _update_weekly 的说明
        self._update_weekly()

        if self.order:
            return

        if self._bb_bot is None:
            # 周线样本还没攒够（约 bb_period 周），不交易
            return

        if not self.position:
            # 空仓：跌破下轨 + RSI 超卖，两个条件同时成立才抄底。比的是"状态"不是
            # "下穿事件"，但空仓这个前提本身就保证了同一轮下跌只买一次
            if self.dataclose[0] < self._bb_bot and self.rsi[0] < self.params.rsi_threshold:
                self.log(f"BUY CREATE, {self.dataclose[0]:.2f}")
                self.order = self.buy()
        elif self.dataclose[0] > self._bb_mid:
            # 持仓：涨破中轨就离场。股数由 sizer 定，市价单下一根 bar 成交
            self.log(f"SELL CREATE, {self.dataclose[0]:.2f}")
            self.order = self.sell()

    def signal_context(self) -> Dict[str, float]:
        """定时监控邮件里展示的信号依据：{展示名: 数值}

        周线样本没攒够时那两项直接不进字典 —— 调用方 monitor/signals.py 只吞
        IndexError，塞个 None 进去会在它的 float() 那里炸掉。
        """
        context = {"收盘价": round(self.dataclose[0], 3)}
        if self._bb_bot is not None:
            context["周布林中轨"] = round(self._bb_mid, 3)
            context["周布林下轨"] = round(self._bb_bot, 3)
        context[f"RSI{self.params.rsi_period}"] = round(self.rsi[0], 3)
        return context

    def overlay_periods(self) -> List[Tuple[str, int]]:
        """行情图上叠加的均线：这里刻意留空

        email_chart 的 period 分支只能"按周期对 close 现算 rolling().mean()"，画出来是
        **日线**均线；本策略判信号用的是自己聚合出来的**周线**中轨，两者不是同一条线。
        周布林带改由 overlay_series() 交出策略实际用的那两个数。
        """
        return []

    def overlay_series(self) -> List[Tuple[str, Dict[str, float]]]:
        """行情图上叠的周布林带：中轨 / 下轨，按日期取值

        交出去的就是 _update_weekly 里算出来、next() 里用来判信号的那两个数，图表层
        不再自己聚合一遍 —— 周线聚合（ISO 周边界、当周用当前 bar 收盘价代表、停牌和
        长假那些没有 bar 的周不进窗口）只有这一份实现。

        整段行情都攒不够 bb_period 个周样本时返回的是两个空字典，图表那边会跳过不画
        （而不是留两条没有线的图例）。
        """
        return [(label, dict(values)) for label, values in self._bands.items()]
