"""回测结果的指标列必须是能格式化的数字

不联网：用合成行情跑真实的 backtrader，断言的是"页面拿到的 par_df 能直接
style.format"。这类问题的表现是页面整块表格渲染不出来，只有跑一遍才知道。
"""

import datetime
import unittest

import pandas as pd

from utils.labels import N_METRICS
from utils.processing import run_backtrader
from utils.schemas import BacktraderParams, StrategyBase


def no_trade_df(periods: int = 120) -> pd.DataFrame:
    """一路单边上涨的行情：均线策略买一次就一直持仓，最后一段没有交易

    用真实行情做不到确定性 —— 某组参数会不会成交取决于当时的数据。
    """
    days = pd.bdate_range("2024-01-01", periods=periods)
    close = [10 + i * 0.05 for i in range(len(days))]
    df = pd.DataFrame(
        {
            "日期": [d.date() for d in days],
            "开盘": close,
            "收盘": [c + 0.02 for c in close],
            "最高": [c + 0.1 for c in close],
            "最低": [c - 0.1 for c in close],
            "成交量": [10000.0] * len(days),
        }
    )
    df.index = pd.to_datetime(df["日期"])
    return df


def make_params() -> BacktraderParams:
    return BacktraderParams(
        start_date=datetime.date(2024, 1, 1),
        end_date=datetime.date(2024, 12, 31),
        start_cash=100000,
        commission_fee=0.0003,
        stake=100,
    )


class MetricColumnTest(unittest.TestCase):
    """指标列不能出现 None / NaN"""

    def setUp(self):
        # 与 config/strategy.yaml 里 Ma 的区间一致
        self.strategy = StrategyBase(name="Ma", params={"maperiod": range(10, 31)})
        self.par_df = run_backtrader(no_trade_df(), self.strategy, make_params())
        self.metric_cols = list(self.par_df.columns[-N_METRICS:])

    def test_metric_columns_are_plain_floats(self):
        """分析器算不出结果时会返回 None，页面表格会因此整块渲染不出来

        只要有一组参数没交易，这一列就是 object 类型（None 混着 float），
        style.format("{:.4f}") 抛 unsupported format string passed to NoneType。
        """
        for col in self.metric_cols:
            self.assertEqual(self.par_df[col].dtype, "float64", f"{col} 不是 float 列")
            self.assertFalse(self.par_df[col].isna().any(), f"{col} 里还有空值")
            self.assertTrue(all(v is not None for v in self.par_df[col]), f"{col} 里还有 None")

    def test_no_trade_metrics_are_zero(self):
        """整段没交易 = 没收益、没回撤、没夏普，填 0 而不是 nan"""
        for col in self.metric_cols:
            self.assertEqual(set(self.par_df[col]), {0.0}, f"{col} 应该全是 0")

    def test_result_is_stylable(self):
        """页面那一步格式化要能跑通 —— 这是这个 bug 的实际表现"""
        from utils.labels import METRIC_PRECISION, display_name

        display = self.par_df.rename(columns=display_name)
        cols = list(display.columns[-N_METRICS:])

        # 不抛异常即通过；抛的就是 NoneType.__format__
        display.style.format(f"{{:.{METRIC_PRECISION}f}}", subset=cols).highlight_max(subset=cols)
