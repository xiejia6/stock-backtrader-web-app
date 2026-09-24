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


if __name__ == "__main__":
    unittest.main()
