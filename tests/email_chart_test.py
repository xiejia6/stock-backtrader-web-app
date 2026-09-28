"""邮件图（charts/email_chart.py）的叠加线与买卖点

这张图以前零覆盖，而本次改动整个落在它身上：叠加线多了一种来源 —— 策略按日期交上来
的序列（周布林带），走的是和"拿 close 现算 rolling(period).mean()"完全不同的分支。

不渲染成 PNG 再比像素，那样只能看出"图变了"、看不出画错在哪。_plot_signal 收一个现成
的 Axes，线条数据直接读。
"""

import unittest

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from charts.email_chart import _plot_signal, render_signal_chart
from monitor.schemas import Overlay, SignalResult, TradePoint

from .monitor_test import make_stock_df


class OverlayPlotTest(unittest.TestCase):
    """两条分支：策略自算的 values 和按周期现算的 period"""

    def setUp(self):
        # 120 根 bar，只画最后 10 根 —— 窗口外的日期正好是"取不到值"
        self.df = make_stock_df([10.0 + i * 0.1 for i in range(120)])
        self.fig = Figure()
        FigureCanvasAgg(self.fig)
        self.ax = self.fig.add_subplot(111)

    def plot(self, result, bars: int = 10):
        view = self.df.tail(bars)
        _plot_signal(self.ax, self.df, view, result, "test")
        return view

    def lines(self) -> dict:
        return {line.get_label(): line for line in self.ax.get_lines()}

    def dates(self, count: int) -> list:
        return [ts.strftime("%Y-%m-%d") for ts in self.df.index[-count:]]

    def test_values_overlay_lands_on_its_own_dates(self):
        """策略交上来的序列按日期取值，窗口里没值的日子是 NaN（线断在那儿）"""
        keys = self.dates(3)
        result = SignalResult(overlays=[Overlay(label="BB low", values=dict.fromkeys(keys, 7.5))])

        view = self.plot(result)

        y = self.lines()["BB low"].get_ydata()
        self.assertEqual(len(y), len(view), "线的长度得和窗口对齐")
        self.assertTrue(np.isnan(y[:7]).all(), "窗口里前七根没值")
        self.assertEqual(list(y[7:]), [7.5, 7.5, 7.5])

    def test_period_overlay_averages_over_full_history(self):
        """日线均线按**完整**历史算完再截到窗口

        Ma / MaCross 走的是这条分支（overlay_periods），别在改 values 那条路时改坏
        它：窗口只有 10 根、均线周期 20，要是在窗口上现算，前 19 根全是空的。
        """
        result = SignalResult(overlays=[Overlay(label="MA20", period=20)])

        view = self.plot(result)

        y = self.lines()["MA20"].get_ydata()
        expected = self.df["close"].rolling(20).mean().reindex(view.index).to_numpy()
        self.assertFalse(np.isnan(y).any(), "按完整历史算的话窗口里一根都不该缺")
        np.testing.assert_allclose(y, expected)

    def test_series_with_no_value_in_the_window_is_not_plotted(self):
        """整段都没值就不画 —— 画一条空线只会在图例里留个名字"""
        result = SignalResult(overlays=[Overlay(label="BB low", values={"1999-01-01": 7.5})])

        self.plot(result)

        self.assertEqual(list(self.lines()), ["Close"])

    def test_trades_outside_the_window_are_skipped(self):
        """买卖点按日期落位，窗口外的直接跳过"""
        inside = self.dates(1)[0]
        result = SignalResult(
            trades=[
                TradePoint(date="1999-01-01", action="SELL", price=1.0),
                TradePoint(date=inside, action="BUY", price=12.0),
            ]
        )

        view = self.plot(result)

        self.assertEqual(len(self.ax.collections), 1, "窗口外那个点不该画出来")
        self.assertEqual(self.ax.collections[0].get_offsets().tolist(), [[len(view) - 1, 12.0]])


class RenderTest(unittest.TestCase):
    """整条渲染链路还是通的"""

    def test_renders_a_png(self):
        df = make_stock_df([10.0 + i * 0.1 for i in range(120)])
        result = SignalResult(overlays=[Overlay(label="BB low", values={df.index[-1].strftime("%Y-%m-%d"): 7.5})])

        png = render_signal_chart(df, result, "600519")

        self.assertTrue(png.startswith(b"\x89PNG"), "返回的不是 PNG")


if __name__ == "__main__":
    unittest.main()
