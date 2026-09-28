"""BollRsi 策略测试

分两层：
- BollRsiStrategyTest 照 tests/ma_test.py 走真实行情 + 参数寻优，验证能跑通
- WeeklyBandTest 用合成行情断言周线聚合算出来的数值。周线是本策略唯一"自己算"
  的部分（RSI 交给 backtrader），真实行情里算错了也看不出来 —— 带子偏一点照样
  有买卖信号，只是和你以为的不是一回事。

注意 WeeklyBandTest 只验证带子算得对不对，**不验证能不能出信号**：它用的行情是
专门为"正好压在窗口边界上"造的。策略在真实行情上常年零成交是另一回事，见
strategy/boll_rsi.py 里关于 ADX 的那段说明。
"""

import unittest

import pandas as pd

from monitor import signals
from strategy import BollRsiStrategy

from .base_test import StrategyTest, run_back_trader

# 策略默认参数，测试里显式写全，免得改了默认值就把下面的期望值带偏
PARAMS = {
    "bb_period": 20,
    "bb_devfactor": 2,
    "rsi_period": 14,
    "rsi_threshold": 30,
}


class BollRsiStrategyTest(StrategyTest):
    """boll rsi strategy test"""

    def test_boll_rsi(self):
        self.result = run_back_trader(
            self.cerebro,
            BollRsiStrategy,
            bb_period=[20],
            rsi_threshold=range(25, 41, 5),
        )


def weekly_frame(weeks: int, last_close: float) -> pd.DataFrame:
    """造一段日线：前面整周都横在 10 元，只有最后一根 bar 收在 last_close

    起点 2024-01-01 是周一，7 根 bar 正好一个 ISO 周，周界和策略认的对齐。
    只造 close/high/low，够 FastPandasData 用了。
    """
    closes = [10.0] * (weeks * 7 - 1) + [last_close]
    n = len(closes)
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=n, freq="D").strftime("%Y-%m-%d"),
            "open": closes,
            "close": closes,
            "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes],
            "volume": [1000.0] * n,
        }
    )
    frame.index = pd.to_datetime(frame["date"])
    return frame


class WeeklyBandTest(unittest.TestCase):
    """周线聚合与布林带数值"""

    def test_band_matches_hand_calculation(self):
        """窗口 = 已走完的 19 周（都是 10 元）+ 当周收盘 8 元

        中轨 = (19×10 + 8) / 20 = 9.9
        标准差 = sqrt((19×0.1² + 1.9²) / 20) = 0.43589…
        下轨 = 9.9 - 2×标准差 = 9.028
        """
        result = signals.detect_signal(weekly_frame(weeks=26, last_close=8.0), "BollRsi", PARAMS)

        self.assertEqual(result.context["周布林中轨"], 9.9)
        self.assertEqual(result.context["周布林下轨"], 9.028)

    def test_no_band_before_enough_weeks(self):
        """周数不够时不给带子，也不该拿半截窗口硬算

        10 周扣掉指标预热那几周，攒不够 bb_period-1=19 个周收盘价，
        此时 context 里必须没有这两项（而不是留个 None，那会让监控那边 float() 炸掉）。
        """
        result = signals.detect_signal(weekly_frame(weeks=10, last_close=10.0), "BollRsi", PARAMS)

        self.assertNotIn("周布林中轨", result.context)
        self.assertNotIn("周布林下轨", result.context)


class OverlaySeriesTest(unittest.TestCase):
    """交给图表的那条带子（overlay_series -> Overlay.values）

    图上画的和判信号用的必须是同一份实现、同几个数，否则"看着贴着下轨"说明不了任何
    事。所以这里断的不是"图能画出来"，而是"画出来的就是那个判据"。
    """

    def test_last_bar_matches_signal_context(self):
        """最后一根 bar 上的带子值要和 signal_context 完全相等

        两边都 round(...,3)，所以是相等而不是"接近" —— 图上给 9.9、邮件正文写
        9.8998 这种事不该发生。
        """
        result = signals.detect_signal(weekly_frame(weeks=26, last_close=8.0), "BollRsi", PARAMS)

        bands = {o.label: o.values for o in result.overlays}
        self.assertEqual(list(bands), ["BB mid", "BB low"])
        self.assertEqual(bands["BB mid"][result.bar_date], result.context["周布林中轨"])
        self.assertEqual(bands["BB low"][result.bar_date], result.context["周布林下轨"])

    def test_overlays_are_series_not_periods(self):
        """走的是 values 那条路，不是日线均线

        带子是按 ISO 周自己聚合出来的，period 分支拿 close 现算 rolling(N).mean()
        画出来是**日线**均线，不是同一条线。图例名还必须是 ASCII：邮件图没有中文字体。
        """
        result = signals.detect_signal(weekly_frame(weeks=26, last_close=8.0), "BollRsi", PARAMS)

        for overlay in result.overlays:
            self.assertIsNone(overlay.period, f"{overlay.label} 不该按周期现算")
            self.assertTrue(overlay.values, f"{overlay.label} 没有交上来任何值")
            self.assertTrue(overlay.label.isascii(), f"图例名 {overlay.label!r} 不是 ASCII，邮件图会画成方块")

    def test_band_start_does_not_depend_on_rsi_period(self):
        """带子从哪根 bar 开始有值，与 rsi_period 无关

        RSI 有预热期（period+1 根 bar 都走 prenext()），早期实现只在 next() 里推进
        周线状态，那些 bar 的周界就丢了 —— 实测：rsi_period 从 5 改成 14，带子整体
        晚两周出现（2024-05-27 vs 2024-05-13）。调 RSI 周期不该挪动布林带的起点。
        """

        def first_bar(rsi_period: int) -> str:
            result = signals.detect_signal(
                weekly_frame(weeks=26, last_close=10.0), "BollRsi", {**PARAMS, "rsi_period": rsi_period}
            )
            low = next(o.values for o in result.overlays if o.label == "BB low")
            return min(low)

        # 26 周 = 182 根 bar，攒够 bb_period-1=19 个走完的周之后，第 20 周的第一根
        # （0 起第 133 根，2024-01-01 + 133 天）就该有带子了
        self.assertEqual(first_bar(14), "2024-05-13")
        self.assertEqual(first_bar(5), "2024-05-13")
        self.assertEqual(first_bar(20), "2024-05-13")


if __name__ == "__main__":
    unittest.main()
