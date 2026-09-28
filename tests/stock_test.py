"""两张图怎么画：K 线图（charts/stock.py）的叠加线与买卖点、净值曲线（charts/results.py）

这里盯的是几处只能"看输出"才发现的坑：

- 策略自算的带子按**日期**对齐到类目轴，取不到的日子必须是 None 而不是 NaN ——
  pyecharts 把 NaN 原样写进 JSON，而 JSON 的 null 才是"这天没有数据"
- 成交量那条 Bar 的 visualMap 用 seriesIndex 指的是**位置**不是名字：K 线上每多叠
  一条线，这个下标就得跟着数。写死的后果是成交量**静默**失去涨跌配色，不报错
- 买卖点会出现在两张图上，纵轴量纲不同（K 线是成交价，曲线是那天的累计收益率）。
  标错高度不会报错，三角只是飘在曲线外面

断言走 dump_options() 而不是翻 pyecharts 的内部结构：那是浏览器真正收到的东西。
"""

import json
import unittest

import pandas as pd

from charts.results import draw_equity_curve
from charts.stock import draw_pro_kline


def kline_frame(bars: int = 40) -> pd.DataFrame:
    """中文列名的行情，形状和 utils/data.py 交给图表层的一致"""
    return pd.DataFrame(
        {
            "日期": pd.date_range("2024-01-01", periods=bars).date,
            "开盘": [10.0] * bars,
            "收盘": [10.0 + i * 0.1 for i in range(bars)],
            "最低": [9.5] * bars,
            "最高": [11.0] * bars,
            "成交量": [1000.0] * bars,
        }
    )


def options_of(chart) -> dict:
    return json.loads(chart.dump_options())


def series_named(chart, name: str) -> dict:
    for series in options_of(chart)["series"]:
        if series.get("name") == name:
            return series
    raise AssertionError(f"图上没有 {name!r} 这条 series")


class OverlaySeriesTest(unittest.TestCase):
    """策略自算的带子怎么落到类目轴上

    图例名经 utils/labels.display_name 映射过：这张图是浏览器渲染的，用的是中文名
    （邮件图才是 ASCII，见 charts/email_chart.py 的模块说明）。
    """

    def setUp(self):
        self.df = kline_frame()
        self.band = {"BB low": {"2024-02-05": 9.1, "2024-02-06": 9.2}}

    def test_values_land_on_their_own_dates(self):
        """{日期: 值} 按日期落到对应那一格，其余是 null（折线自动断开）"""
        data = series_named(draw_pro_kline(self.df, overlays=self.band), "周布林下轨")["data"]

        self.assertEqual(len(data), len(self.df), "带子得跟 x 轴一样长")
        # 第一格是 "2024-01-01"，类目轴按日推进，所以 02-05 落在第 35 格
        self.assertEqual(data[34], ["2024-02-04", None])
        self.assertEqual(data[35], ["2024-02-05", 9.1])
        self.assertEqual(data[36], ["2024-02-06", 9.2])
        self.assertEqual(data[37], ["2024-02-07", None])

    def test_gap_is_null_not_nan(self):
        """没值的日子必须是 null

        NaN 在 Python 的 json 里长得像个数，图上也画得出来一条断线 —— 但那份 options
        已经不是合法 JSON 了，换个严格的前端就整张图白屏。
        """
        data = series_named(draw_pro_kline(self.df, overlays=self.band), "周布林下轨")["data"]

        self.assertIsNone(data[0][1])
        self.assertNotIsInstance(data[0][1], float)

    def test_no_overlay_leaves_the_ma_lines_alone(self):
        """不传叠加线时，图上还是 MA5/10/20/30 四条"""
        names = [s.get("name") for s in options_of(draw_pro_kline(self.df))["series"]]

        self.assertEqual(names, ["日K", "MA5", "MA10", "MA20", "MA30", "成交量"])


class VolumeVisualMapTest(unittest.TestCase):
    """成交量的涨跌配色指的必须是成交量那条 series"""

    def test_series_index_survives_the_new_band_lines(self):
        """带子是在「日K」和「成交量」之间插进去的，下标必须跟着数

        实测（2026-09-24）：不加带子时成交量在第 5 位、加两条带子后在第 7 位。
        原先是写死的 5，加了 6/7 就指到带子上了。
        """
        for overlays, expected in (({}, 5), ({"BB mid": {}, "BB low": {}}, 7)):
            with self.subTest(overlays=list(overlays)):
                options = options_of(draw_pro_kline(kline_frame(), overlays=overlays))
                names = [s.get("name") for s in options["series"]]

                self.assertEqual(options["visualMap"][0]["seriesIndex"], expected)
                self.assertEqual(
                    names[expected],
                    "成交量",
                    "visualMap 指到别的 series 上了，成交量会静默失去涨跌配色",
                )


class MarkPointTest(unittest.TestCase):
    """买卖点用 markPoint 挂在「日K」上，不额外占 series 位置"""

    def setUp(self):
        self.df = kline_frame()
        self.trades = pd.DataFrame(
            [
                {"date": "2024-02-05", "action": "BUY", "price": 9.1},
                {"date": "2024-02-06", "action": "SELL", "price": 9.2},
            ]
        )

    def test_marks_do_not_add_series(self):
        """多两条 markPoint 不该改变 series 的条数 —— 否则 volume 的 seriesIndex 就废了"""
        before = [s.get("name") for s in options_of(draw_pro_kline(self.df))["series"]]
        after = [s.get("name") for s in options_of(draw_pro_kline(self.df, trades=self.trades))["series"]]

        self.assertEqual(before, after)

    def test_buy_and_sell_point_the_opposite_ways(self):
        """买是朝上的红三角、卖是倒过来的绿三角"""
        marks = series_named(draw_pro_kline(self.df, trades=self.trades), "日K")["markPoint"]["data"]

        self.assertEqual(
            marks,
            [
                {
                    "coord": ["2024-02-05", 9.1],
                    "symbol": "triangle",
                    "symbolRotate": 0,
                    "symbolSize": 12,
                    "itemStyle": {"color": "#ec0000"},
                },
                {
                    "coord": ["2024-02-06", 9.2],
                    "symbol": "triangle",
                    "symbolRotate": 180,
                    "symbolSize": 12,
                    "itemStyle": {"color": "#00da3c"},
                },
            ],
        )


def curve_frame() -> pd.DataFrame:
    """run_equity_curve 那条曲线的形状：DatetimeIndex + value / cum_return 两列"""
    return pd.DataFrame(
        {"value": [100.0, 101.0, 99.0], "cum_return": [0.0, 1.0, -1.0]},
        index=pd.to_datetime(["2024-02-05", "2024-02-06", "2024-02-07"]),
    )


class EquityCurveMarkerTest(unittest.TestCase):
    """净值曲线上的买卖点：三角落在**那天的累计收益率**上，不是成交价"""

    def setUp(self):
        self.trades = pd.DataFrame(
            [
                {"date": "2024-02-05", "action": "BUY", "price": 9.1},
                {"date": "2024-02-06", "action": "SELL", "price": 9.2},
            ]
        )

    def marks(self, trades=None) -> list:
        """曲线的纵轴只有一条 series，它的 markPoint 就是买卖点"""
        return options_of(draw_equity_curve(curve_frame(), trades))["series"][0]["markPoint"]["data"]

    def test_triangles_sit_on_their_cum_return(self):
        """y 取的是曲线自己那天的值

        顺手把 9.1 / 9.2（成交价）和 0.0 / 1.0（累计收益率）拉开距离：谁把 price 直接
        当 y 传过来，这里就报红。0.0 那一天还顺手钉住"正好是 0 的收益率不能被当成没值"
        """
        self.assertEqual(
            [m["coord"] for m in self.marks(self.trades)],
            [["2024-02-05", 0.0], ["2024-02-06", 1.0]],
        )

    def test_marks_are_the_same_symbols_as_the_kline(self):
        """两张图上的同一笔委托必须是同一套符号

        纵轴不同是设计（价格 vs 收益率），但三角的朝向/颜色/大小不一样就是 bug ——
        会让人怀疑有一张标错了。
        """
        kline = series_named(draw_pro_kline(kline_frame(), trades=self.trades), "日K")["markPoint"]["data"]
        curve = self.marks(self.trades)

        without_coord = [{k: v for k, v in mark.items() if k != "coord"} for mark in kline]
        self.assertEqual([{k: v for k, v in mark.items() if k != "coord"} for mark in curve], without_coord)

    def test_trade_outside_the_window_is_dropped(self):
        """曲线覆盖不到的那天不画

        委托只可能在回测区间内产生，正常取不到；但顺手画在 0 上会被读成"这天的收益率
        是 0" —— 一个看着很合理的假信号。
        """
        trades = pd.DataFrame([{"date": "2024-03-01", "action": "BUY", "price": 9.1}])

        self.assertEqual(self.marks(trades), [])

    def test_no_trades_still_draws(self):
        """一笔没成交的行情（比如平的行情里策略不下单）也得画得出来"""
        self.assertEqual(self.marks(), [])


class SplitDataTest(unittest.TestCase):
    """split_data 不能往调用方的 df 上写列"""

    def test_the_caller_frame_is_left_untouched(self):
        """那份 df 是 st.cache_data 缓存住的 market.df

        往里塞 index/rise 会跟着 to_backtrader_df 流进回测，改变 run_backtrader 的
        缓存键 —— K 线画在回测之前还是之后，会算出两个不一样的键，白跑一轮寻优。
        """
        df = kline_frame()
        before = list(df.columns)

        draw_pro_kline(df)

        self.assertEqual(list(df.columns), before)


if __name__ == "__main__":
    unittest.main()
