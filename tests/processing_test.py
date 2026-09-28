"""页面侧的行为：回测指标列要能格式化、取数不重试且空表不进缓存、重试按钮真重新拉、
「策略回测」那一块出表格、净值曲线和补充卡片

不联网：用合成行情跑真实的 backtrader，断言的是"页面拿到的 par_df 能直接
style.format"。这类问题的表现是页面整块表格渲染不出来，只有跑一遍才知道。

取数那部分桩在 utils.processing.fetch_market_data 上（不是更下层的 baostock）：
要断言的是"网页用几次尝试去调它"，桩在下面就看不出这个参数了。

重试按钮和净值曲线那两部分跑真的 AppTest（内存里的 Streamlit 脚本运行器）：前者要验的
正是"点了之后当轮就重新发请求"，取决于 on_click 回调跑在脚本体之前；后者要验的是那个
下拉框 rerun 之后表格还在不在 —— 两件事换成人肉读代码都看不出来。
"""

import datetime
import json
import math
import os
import sys
import unittest

import pandas as pd
from streamlit.testing.v1 import AppTest

from frames.sidebar import DEFAULT_CASH, DEFAULT_YEARS, years_ago
from utils import processing
from utils.data import FETCH_ATTEMPTS, MarketData, to_backtrader_df
from utils.labels import METRIC_PRECISION, N_METRICS, combo_label, display_name
from utils.processing import (
    LOT_SIZE,
    _avg_hold_days,
    _cached_market_data,
    full_position_cash,
    run_backtrader,
    run_equity_curve,
)
from utils.schemas import AkshareParams, BacktraderParams, StrategyBase

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 这个脚本**只能是 ASCII**。AppTest.from_string 落盘时是
# `path.write_text(script)`（streamlit/testing/v1/app_test.py:215，没写 encoding），
# Windows 上按 GBK 写、Streamlit 那边按 UTF-8 读，中文字符串会让脚本编译直接报
# UnicodeDecodeError —— 报错信息还指向临时目录，很难联想到是自己写了句中文注释。
_RETRY_SCRIPT = """
import os, sys
os.chdir({root!r})
sys.path.insert(0, {root!r})
import pandas as pd
import streamlit as st
from utils import processing
from utils.data import MarketData
from utils.processing import _cached_market_data
from utils.schemas import AkshareParams
from backtrader_app import retry_button

params = AkshareParams(symbol="000001", period="daily", start_date="20230101",
                       end_date="20251231", adjust="qfq")

# Count fetches in session_state so the tally survives reruns.
if "total" not in st.session_state:
    st.session_state["total"] = 0


def fake_fetch(p, attempts=1):
    st.session_state["total"] += 1
    return MarketData(pd.DataFrame(), "")


processing.fetch_market_data = fake_fetch

# _cached_market_data, not gen_market_data: the empty table must STAY cached here,
# otherwise the cache would already be empty and the button would look like it works
# even if it were wired to nothing.
_cached_market_data(params)
_cached_market_data(params)
retry_button(params, key="retry_fetch_error")
""".format(
    root=_ROOT
)


def no_trade_df(periods: int = 120) -> pd.DataFrame:
    """一路走平的行情：均线策略一次都不动手

    走 to_backtrader_df，不自己摆英文列名 —— run_backtrader 收到的是它的出口，
    而 PandasData 是按列名自动认 open/high/low/close/volume 的。这里原先直接放的
    中文列名，六个字段一个都认不出来，每根 bar 读到的都是 NaN：策略一根都不成交、
    指标确实全是 0，用例于是**因为没数据**而绿。

    走平也是故意的：收盘价等于均线，而 Ma 的买入条件是严格大于，永远不成立 ——
    这样"没交易 → 指标全 0"验的才是这条，而不是又绕回没数据。
    """
    days = pd.bdate_range("2024-01-01", periods=periods)
    flat = 10.0
    return to_backtrader_df(
        pd.DataFrame(
            {
                "日期": [d.date() for d in days],
                "开盘": [flat] * len(days),
                "收盘": [flat] * len(days),
                "最高": [flat + 0.1] * len(days),
                "最低": [flat - 0.1] * len(days),
                "成交量": [10000.0] * len(days),
            }
        )
    )


def make_params(**overrides) -> BacktraderParams:
    """默认一套回测参数，用例只覆盖自己关心的那几个

    full_position 默认 False，也就是侧边栏「详细模式」**开着**那一档（那档才用得上
    本金和股数）；关着那一档由 FullPositionTest 显式传 True。
    """
    base = dict(
        start_date=datetime.date(2024, 1, 1),
        end_date=datetime.date(2024, 12, 31),
        start_cash=100000,
        commission_fee=0.0003,
        stake=100,
    )
    return BacktraderParams(**{**base, **overrides})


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


class ComboLabelTest(unittest.TestCase):
    """下拉框里的参数标签"""

    def test_integer_params_do_not_grow_a_decimal_point(self):
        """`均线周期=15`，不是 `均线周期=15.0`

        par_df 是 iterrows() 一行行读的，一行里同时装着参数（int）和指标（float），
        整行会被抬成 float —— 表格里显示 15 的那个参数，直接格式化就成了 15.0。
        """
        par_df = run_backtrader(
            no_trade_df(), StrategyBase(name="Ma", params={"maperiod": range(10, 13)}), make_params()
        )
        param_cols = list(par_df.columns[:-N_METRICS])

        self.assertNotIn(".0", combo_label(par_df.iloc[1], param_cols))
        self.assertEqual(combo_label(par_df.iloc[1], param_cols), "均线周期=11")


def trending_df(periods: int = 200) -> pd.DataFrame:
    """有涨有跌的行情：均线来回穿，交易够多，两种下单方式的差别才露得出来

    一路单调的行情只会买一次然后一直拿着，全仓和固定股数都赚，差别只是倍数，
    除此之外看不出什么。
    """
    days = pd.bdate_range("2024-01-01", periods=periods)
    close = [10 + 3 * math.sin(2 * math.pi * i / 40) for i in range(periods)]
    return to_backtrader_df(
        pd.DataFrame(
            {
                "日期": [d.date() for d in days],
                "开盘": close,
                "收盘": close,
                "最高": [c + 0.1 for c in close],
                "最低": [c - 0.1 for c in close],
                "成交量": [10000.0] * periods,
            }
        )
    )


def normalized_df(rows: int = 2) -> pd.DataFrame:
    """fetch_market_data 出口的样子：中文列名、日期是 date"""
    days = pd.bdate_range("2024-01-01", periods=rows)
    return pd.DataFrame(
        {
            "日期": [d.date() for d in days],
            "开盘": [10.0] * rows,
            "收盘": [10.5] * rows,
            "最高": [10.6] * rows,
            "最低": [9.9] * rows,
            "成交量": [1000.0] * rows,
        }
    )


def market_data(rows: int = 2, name: str = "平安银行") -> MarketData:
    return MarketData(normalized_df(rows), name)


def ak_params(symbol: str = "515080") -> AkshareParams:
    return AkshareParams(symbol=symbol, period="daily", start_date="20230101", end_date="20251231", adjust="qfq")


class PageFetchTest(unittest.TestCase):
    """网页取数：不重试，且空表不留缓存

    桩掉的是 utils.processing.fetch_market_data 而不是 baostock：这里要断言的恰好是
    "网页用几次尝试去调它"，桩在更下层就看不见这个参数了。
    """

    def setUp(self):
        self._original_fetch = processing.fetch_market_data
        self.attempts: list = []
        # 缓存是进程级的，不清理会串到别的用例
        _cached_market_data.clear()

    def tearDown(self):
        processing.fetch_market_data = self._original_fetch
        _cached_market_data.clear()

    def stub(self, results: list) -> None:
        """接口按脚本依次返回；顺手记下每次被要求尝试几次

        默认值刻意抄真函数的 FETCH_ATTEMPTS 而不是 PAGE_ATTEMPTS：万一哪天网页侧
        忘了传 attempts，这里记到的就会是 4，用例才会红。拿 PAGE_ATTEMPTS 当默认值
        的话，漏传和传对了记下来是一样的，等于没断言。
        """
        queue = list(results)

        def fetch(params, attempts=FETCH_ATTEMPTS):
            self.attempts.append(attempts)
            return queue.pop(0) if len(queue) > 1 else queue[0]

        processing.fetch_market_data = fetch

    def test_page_does_not_retry(self):
        """网页让取数只尝试一次 —— 重试是定时任务那条路的事，页面上靠用户手点"""
        self.stub([market_data()])

        processing.gen_market_data(ak_params())

        self.assertEqual(self.attempts, [1], "网页侧应该写死一次尝试")

    def test_empty_result_is_not_cached(self):
        """空表不许留缓存

        st.cache_data 默认没有 ttl，留一次就等于留到进程重启；而且缓存键只认被装饰
        函数自己的代码，改 utils/data.py 里的取数逻辑并不会让它失效。

        真踩到过：515080 在接口被掐那一刻取到空表被缓存住，接口恢复之后页面还一直
        说「没取到 515080 的行情数据」，接口一次都没再问 —— 看起来就像 ETF 那条路是坏的。
        """
        self.stub([MarketData(pd.DataFrame(), "")])
        self.assertTrue(processing.gen_market_data(ak_params()).df.empty)

        # 接口这会儿恢复了
        self.stub([market_data()])
        market = processing.gen_market_data(ak_params())

        self.assertFalse(market.df.empty, "第二次还是空表 = 空表被缓存住了")
        self.assertEqual(len(self.attempts), 2, "第二次压根没问接口")

    def test_name_survives_the_cache(self):
        """标的名要跟着行情一起被缓存住 —— 它是页面 K 线图的标题

        MarketData 是 NamedTuple，st.cache_data 走的是 pickle，取回来还得有名字。
        """
        self.stub([market_data(name="中证红利ETF招商")])

        market = processing.gen_market_data(ak_params("515080"))

        self.assertEqual(market.name, "中证红利ETF招商")

    def test_ok_result_is_still_cached(self):
        """有数据那次照常走缓存 —— 别修 bug 把缓存一起修没了"""
        self.stub([market_data()])

        processing.gen_market_data(ak_params())
        processing.gen_market_data(ak_params())

        self.assertEqual(len(self.attempts), 1)

    def test_cache_is_per_symbol(self):
        """一只票的空表不该把别的票也带空"""
        self.stub([market_data()])
        processing.gen_market_data(ak_params("000001"))

        self.stub([MarketData(pd.DataFrame(), "")])
        processing.gen_market_data(ak_params("515080"))

        self.stub([market_data()])
        self.assertFalse(processing.gen_market_data(ak_params("000001")).df.empty)


class RetryButtonTest(unittest.TestCase):
    """「重试」按钮点下去必须当轮就重新问接口

    页面不重试是有意的（让用户自己再点），所以这个按钮是取数失败后唯一的出路，
    它要是不灵，用户就只能刷新浏览器。

    关键在于它是 st.button(on_click=...) 而不是 `if st.button(...): clear(...)`：
    内联那版清缓存发生在脚本体**之后**，这一轮该失败还是失败，页面纹丝不动。
    这条用例跑的是真 AppTest，点击触发的 rerun 里数了一遍接口被问了几次 ——
    内联写法下这个数不会涨。
    """

    def setUp(self):
        self._cwd = os.getcwd()
        # 脚本会把 processing.fetch_market_data 换成假的（同进程，会一直留着），
        # 别的用例（PageFetchTest）保存/恢复的是那一刻的值，所以这里必须先记下真的
        self._original_fetch = processing.fetch_market_data
        _cached_market_data.clear()
        self.at = AppTest.from_string(_RETRY_SCRIPT)
        self.at.run()
        self.assertEqual(list(self.at.exception), [], "重试按钮那个脚本自己抛异常了")

    def tearDown(self):
        # 脚本里有 os.chdir（backtrader_app 在 import 时就按相对路径读 config），
        # 不还原会把后面所有用例的 cwd 一起带走
        os.chdir(self._cwd)
        processing.fetch_market_data = self._original_fetch
        _cached_market_data.clear()

    def test_clicking_it_refetches_in_the_same_run(self):
        self.assertEqual(self.at.session_state["total"], 1, "同一组参数问了两遍接口？缓存没生效")

        self.at.run()
        self.assertEqual(self.at.session_state["total"], 1, "没人点按钮，不该重新问接口")

        self.assertEqual([b.label for b in self.at.button], ["重试"])
        self.at.button[0].click().run()

        self.assertEqual(list(self.at.exception), [])
        self.assertEqual(
            self.at.session_state["total"],
            2,
            "点了重试却没重新问接口 —— 清缓存多半写成了内联 if st.button(...)",
        )


class FullPositionTest(unittest.TestCase):
    """「详细模式」关掉时走 FullPositionSizer，结果必须和固定股数不一样

    这条同时盯着两件事：

    1. run_backtrader 真的按 full_position 分了支；
    2. full_position 真的进了缓存键 —— run_backtrader 是 @st.cache_data 包着的，
       键来自 model_hash_func 的 model_dump()，字段不在模型里就等于没参与计算，
       于是切了开关还端出上一种模式的结果。两种结果长得一模一样（都是收益/回撤/
       夏普三列），肉眼根本分不出来，只能靠这条用例。
    """

    def setUp(self):
        self.df = trending_df()
        self.strategy = StrategyBase(name="Ma", params={"maperiod": [15]})

    def test_full_position_deploys_far_more_capital(self):
        fixed = run_backtrader(self.df, self.strategy, make_params(full_position=False))
        full = run_backtrader(self.df, self.strategy, make_params(full_position=True))

        self.assertNotEqual(
            fixed["return"].iloc[0],
            full["return"].iloc[0],
            "两种下单方式算出来一模一样 —— 开关没接上，或者 full_position 没进缓存键",
        )
        # 固定 100 股在这段行情里只占本金 1% 上下，全仓是 ~98%，回撤理应差一个数量级。
        # 实测（2026-09-23，200 根正弦行情、maperiod=15）：固定股数 0.12%，全仓 22.95%。
        # 这里只卡 5 倍，留足余量 —— 它要挡的是「开关接错了、两边跑的是同一个 sizer」，
        # 不是精确复现某组数值。
        self.assertGreater(
            full["dd"].iloc[0],
            fixed["dd"].iloc[0] * 5,
            "全仓的回撤没比固定股数大，八成是两边用了同一个 sizer",
        )

    def test_tiny_capital_still_trades(self):
        """本金小到买不起一手，也不能变成「一笔都不成交、指标全 0」

        全仓的股数是 `int(cash * headroom / close / 100) * 100`，本金不够一手就返回
        0 股，而 0 股的委托**根本不会被创建**（见 FullPositionSizer）—— 于是"能不能
        成交"反过来由本金决定：同一段行情、同一个策略，只因为本金填小了，表格就全 0，
        还不报错。run_backtrader 因此在 full_position 时把本金兜到"最贵那根 bar 也买得
        起一手"之上。

        实测（2026-09-24，200 根正弦行情、maperiod=15，一手要 1300）：本金 100 兜到
        1326.53 之后成交 5 笔 —— 和本金 100 万成交的笔数一模一样；不兜底时这里全是 0。
        """
        broke = run_backtrader(self.df, self.strategy, make_params(start_cash=100, full_position=True))

        self.assertNotEqual(broke["return"].iloc[0], 0.0, "本金买不起一手就一笔都不成交了")
        self.assertNotEqual(broke["dd"].iloc[0], 0.0, "没成交就没有回撤 —— 这条也在报「一笔都没成交」")

    def test_detailed_mode_keeps_the_capital_you_typed(self):
        """兜底只管「详细模式」关着那一档；打开时填多少就是多少

        那一档本金和股数都是用户自己填的，"不够一手"是他填出来的结果，不该被悄悄改掉
        —— 改了的话页面上那个数就成了摆设。侧边栏「初始资金」的 help 里也写了这件事。
        """
        fixed = run_backtrader(self.df, self.strategy, make_params(start_cash=100, full_position=False))

        self.assertEqual(
            set(fixed.iloc[0][-3:]),
            {0.0},
            "本意是「固定 100 股 + 本金 100 元 → 一手都买不起、指标全 0」，结果不是",
        )

    def test_full_position_cash_covers_one_lot(self):
        """兜底的本金必须够买最贵那根 bar 上的一手

        要取**最贵**那根而不是第一根：价格一路上涨的话，按第一根算出来的本金到后面就
        买不起了，又回到"后面几笔全被拒"的老问题上。
        """
        dearest = float(self.df["close"].max())

        self.assertGreaterEqual(
            full_position_cash(self.df),
            dearest * LOT_SIZE,
            "兜底本金买不起最贵那根 bar 上的一手，等于没兜",
        )
        # 空表不能抛：run_backtrader 里是先算本金再跑 cerebro，取数失败的空表也走这条路
        self.assertEqual(full_position_cash(self.df.iloc[:0]), 0.0)


class EquityCurveTest(unittest.TestCase):
    """净值曲线：横轴是回测时间，纵轴是累计收益率

    曲线是**另外跑一遍**单组参数得到的（run_backtrader 走参数网格，逐 bar 净值在
    cerebro.run() 返回时就没了），所以最要紧的是两条：曲线覆盖的 bar 和回测区间一致，
    以及它和表格用的是**同一个本金** —— 兜底那段逻辑只有一份（_build_cerebro），
    这里就是盯着它别在第二条路上漏掉。
    """

    def setUp(self):
        self.ma = StrategyBase(name="Ma", params={"maperiod": 15})

    def test_curve_covers_the_backtest_window(self):
        """一根 bar 都不能少：x 轴是从回测区间的第一根到最后一根"""
        df = trending_df()
        params = make_params(full_position=True)

        curve = run_equity_curve(df, self.ma, params).curve

        window = df.loc[params.start_date : params.end_date]
        self.assertNotEqual(len(window), 0, "前置条件：这个窗口里得有 K 线")
        self.assertEqual(curve.index.date.tolist(), window.index.date.tolist(), "曲线的日期和回测区间对不上")

    def test_flat_market_is_a_flat_zero_line_at_the_escalated_cash(self):
        """没有成交就是一条 0% 的平线，而且期初是**兜底后**的本金

        走平行情里 Ma 一次都不动手（买入要求收盘价严格大于均线），所以净值恒等于期初
        本金。本金填 100 时这一档会被兜到 full_position_cash（120 根走平 bar、每股 10
        元 → 1020.41）—— 曲线要是自己 setcash(start_cash) 漏了兜底，画出来就是 100。
        """
        df = no_trade_df()

        curve = run_equity_curve(df, self.ma, make_params(start_cash=100, full_position=True)).curve

        self.assertEqual(set(curve["cum_return"]), {0.0}, "一笔都没成交，收益率应该恒为 0")
        self.assertEqual(set(curve["value"]), {full_position_cash(df)}, "曲线用的本金不是兜底后的那个")

    def test_detailed_mode_keeps_the_capital_you_typed(self):
        """详细模式那档不兜底：本金 100 + 固定 100 股 → 一笔都不成交，平在 100

        和 run_backtrader 的 test_detailed_mode_keeps_the_capital_you_typed 是同一条
        口径 —— 曲线和表格必须说的是同一件事。
        """
        curve = run_equity_curve(no_trade_df(), self.ma, make_params(start_cash=100, full_position=False)).curve

        self.assertEqual(set(curve["value"]), {100.0})
        self.assertEqual(set(curve["cum_return"]), {0.0})

    def test_curve_moves_when_the_strategy_trades(self):
        """有成交就得跟着动，第一个点必须是期初

        实测（2026-09-24，200 根正弦行情、maperiod=15、本金 10 万全仓）：末点 -17.47%。
        表格里同一组参数的年化收益率是 -21.49% —— 口径不同（年化 vs 累计），别拿来比数值。
        """
        curve = run_equity_curve(trending_df(), self.ma, make_params(start_cash=100000, full_position=True)).curve

        self.assertEqual(curve["cum_return"].iloc[0], 0.0, "第一个点就是期初，那根 bar 还没成交")
        self.assertNotEqual(set(curve["cum_return"]), {0.0}, "有成交却画出一条平线，净值没记上")
        self.assertLess(curve["cum_return"].min(), 0, "这段行情回测下来是亏的，曲线得跟着往下走")


class CurveStatsTest(unittest.TestCase):
    """曲线下面那排卡片的数从哪来、和谁对得上

    卡片是「选中那组参数」的补充信息，所以最要紧的是**和表格/曲线说的是同一件事**：
    年化收益率和最大回撤取的是 run_backtrader 用的同一组分析器，应当逐位相同（不是
    近似相同 —— 卡片写 1.895% 而表格那行写 1.894% 就是 bug）；总收益和最高收益是曲线
    自己的两个点。"一笔没成交"时胜率/持仓天数没有定义，必须是 None（页面渲染成「—」），
    不能是 0 —— 0% 胜率读起来像"每笔都亏"。
    """

    def setUp(self):
        self.ma = StrategyBase(name="Ma", params={"maperiod": 15})

    def test_cards_are_the_table_row_for_the_same_combo(self):
        """年化收益率 / 最大回撤和表格里那一行**逐位相同**"""
        df = trending_df()
        params = make_params()

        stats = run_equity_curve(df, self.ma, params).stats
        par_df = run_backtrader(df, StrategyBase(name="Ma", params={"maperiod": [15]}), params)

        self.assertEqual(par_df.loc[0, "return"], stats.annual_return, "卡片和表格的年化收益率不是同一个数")
        self.assertEqual(par_df.loc[0, "dd"], stats.max_drawdown, "卡片和表格的最大回撤不是同一个数")

    def test_curve_cards_are_the_curves_own_points(self):
        """总收益是曲线最后一点、最高收益是曲线最高点（两者不是一回事，所以分开验）"""
        equity = run_equity_curve(trending_df(), self.ma, make_params(full_position=True))
        curve, stats = equity.curve, equity.stats

        self.assertEqual(curve["cum_return"].iloc[-1], stats.total_return)
        self.assertEqual(curve["cum_return"].max(), stats.peak_return)
        self.assertNotEqual(stats.peak_return, stats.total_return, "前置条件：这段行情里最高点不该就是终点")

    def test_trade_cards_come_from_the_trades(self):
        """交易次数/胜率来自 TradeAnalyzer，平均持仓天数来自逐 bar 的持仓区间

        实测（2026-09-28，200 根正弦行情 + 均线周期 15 + 详细模式那档）：5 笔平仓、4 笔
        赚钱、已平仓的持仓区间平均 22.6 天。两个数分别来自分析器和 EquityRecorder 记的
        持仓，5 对 5 说明"一进一出"的策略上这两条口径是一致的。
        """
        stats = run_equity_curve(trending_df(), self.ma, make_params()).stats

        self.assertEqual(stats.trade_count, 5)
        self.assertEqual(stats.win_rate, 80.0, "4 赚 1 亏 -> 80%")
        self.assertEqual(stats.avg_hold_days, 22.6)

    def test_no_trade_market_has_no_win_rate_or_holding(self):
        """一笔都没成交：次数是 0，胜率和持仓天数是**没有定义**（None），不是 0

        取分析器结果那条路原来会在这条行情上抛 KeyError —— TradeAnalyzer 没交易时连
        `won` / `len` 这些组都不给（见 utils.processing._stat），所以这个用例顺带钉住
        "不炸"。
        """
        stats = run_equity_curve(no_trade_df(), self.ma, make_params()).stats

        self.assertEqual(stats.trade_count, 0)
        self.assertIsNone(stats.win_rate, "没交易过不是 0% 胜率")
        self.assertIsNone(stats.avg_hold_days, "没交易过没有持仓天数可言")

    def test_average_holding_is_calendar_days_not_bars(self):
        """平均持仓按**日历天**算：跨一个周末是 7 天，不是 1 天（周线月线更是差得远）

        还拿在手里的那一段不算 —— 它没有卖点，天数只到窗口末尾（这段的头也在，所以
        "忽略尾段"和"什么都不算"从结果上分得开）。
        """
        self.assertEqual(
            _avg_hold_days(
                ["2024-01-01", "2024-01-02", "2024-01-08", "2024-01-09", "2024-01-15"],
                [0, 100, 100, 0, 100],
            ),
            7.0,
        )
        self.assertIsNone(_avg_hold_days(["2024-01-01", "2024-01-02"], [0, 100]), "只有一段还拿着的持仓")
        self.assertIsNone(_avg_hold_days(["2024-01-01"], [0]), "一笔都没成交")


class BacktestWindowTest(unittest.TestCase):
    """回测区间和行情没有重叠时，要给一句人话

    裸跑 backtrader 是 `IndexError: array assignment index out of range`（它往空数组里
    写日期），报错信息完全指不到"日期填错了"。侧边栏的回测区间是自由填的，把开始日期
    填到最后一根 bar 之后就能碰到，页面上原来是直接弹 traceback。
    """

    def setUp(self):
        self.df = no_trade_df()  # 行情是 2024-01-01 ~ 2024-06-14
        self.future = dict(start_date=datetime.date(2030, 1, 1), end_date=datetime.date(2030, 12, 31))

    def test_run_backtrader_says_what_is_wrong(self):
        with self.assertRaises(ValueError) as ctx:
            run_backtrader(self.df, StrategyBase(name="Ma", params={"maperiod": [15]}), make_params(**self.future))

        self.assertIn("没有 K 线", str(ctx.exception))

    def test_equity_curve_says_what_is_wrong(self):
        """两条路都从 _build_cerebro 起步，护栏也只有一份"""
        with self.assertRaises(ValueError) as ctx:
            run_equity_curve(self.df, StrategyBase(name="Ma", params={"maperiod": 15}), make_params(**self.future))

        self.assertIn("没有 K 线", str(ctx.exception))


def fake_market(ak_params: AkshareParams) -> MarketData:
    """替掉页面取数的桩（column 名和行数对得上就行，不联网）

    日期跟着**今天**走，不写死：侧边栏的回测区间默认是「三年前 ~ 今天」，写死 2024
    的话，等哪天 three-years-ago 越过 2024，「页面按那个区间跑出来的参数网格」和下面
    自己算来比对的这一份就对不上了 —— 一条会自己烂掉的断言。

    行情本身是正弦（60 根一个周期）叠一层 5 日抖动：纯正弦里最优参数永远是第一行，
    「默认选中最好的那组」就退化成了「默认是不是 0」。实测（2026-09-24，Ma 的
    range(10,31)）：最优落在第 19 行，均线周期 28。
    """
    close = [10 + 3 * math.sin(2 * math.pi * i / 60) + 1.0 * math.sin(2 * math.pi * i / 5) for i in range(200)]
    days = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=len(close))
    return MarketData(
        pd.DataFrame(
            {
                "日期": [d.date() for d in days],
                "开盘": close,
                "收盘": close,
                "最高": [c + 0.1 for c in close],
                "最低": [c - 0.1 for c in close],
                "成交量": [10000.0] * len(close),
            }
        ),
        "合成行情",
    )


# 整页跑一遍：真的 backtrader_app.main()，只有取数和调度器换成假的（取数要联网、
# 调度器起线程，都跟这块无关）。桩在 tests.processing_test 里而不是这个字符串里，
# 是为了让中文只出现在 UTF-8 的测试文件里（见上面 _RETRY_SCRIPT 那段说明）。
_PAGE_SCRIPT = """
import os, sys
os.chdir({root!r})
sys.path.insert(0, {root!r})
import backtrader_app
import tests.processing_test as t

backtrader_app.start_scheduler = lambda: None
backtrader_app.gen_market_data = t.fake_market
backtrader_app.main()
""".format(
    root=_ROOT
)


class ResultsBlockTest(unittest.TestCase):
    """「策略回测」那一块：参数表格 + 净值曲线

    这里盯的是那个**下拉框**。它在「开始回测」之后才出现，而 Streamlit 的表单在提交
    过之后 submitted 又会变回 False —— 不把那组参数记进 session_state 的话，换一组
    参数看曲线就等于把整个结果清空（点一下下拉，表格和曲线一起没了，看着像页面崩了）。
    AppTest 里这个 rerun 是真跑的，所以这条测得出。
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self.at = AppTest.from_string(_PAGE_SCRIPT)
        self.at.run()
        self.assertEqual(list(self.at.exception), [], "整页脚本自己抛异常了")
        self.submit()

    def tearDown(self):
        # 脚本里有 os.chdir，不还原会把后面所有用例的 cwd 一起带走
        os.chdir(self._cwd)
        # 脚本还把页面模块里的两个名字换成了假的 —— 同一个进程，换完一直在。别的用例
        # 不跑 main()，但假桩留着迟早会咬人
        page = sys.modules.get("backtrader_app")
        if page is not None:
            from monitor.scheduler import start_scheduler
            from utils.processing import gen_market_data

            page.start_scheduler = start_scheduler
            page.gen_market_data = gen_market_data

    def submit(self) -> None:
        """点「开始回测」"""
        filled = [b for b in self.at.button if b.label == "开始回测"]
        self.assertEqual(len(filled), 1, "没找到「开始回测」按钮")
        filled[0].click().run()
        self.assertEqual(list(self.at.exception), [], "点了「开始回测」之后抛异常了")

    def box(self, label: str):
        """按标签找下拉框 —— 侧边栏也有几个下拉，按下标取会错位"""
        for widget in self.at.selectbox:
            if widget.label == label:
                return widget
        return None

    def expected_params(self) -> BacktraderParams:
        """页面那一轮的参数：侧边栏「详细模式」默认关着（免佣 + 全仓 + 本金给足），
        回测区间默认是「三年前 ~ 今天」"""
        return make_params(
            start_date=years_ago(DEFAULT_YEARS),
            end_date=datetime.date.today(),
            start_cash=DEFAULT_CASH,
            commission_fee=0.0,
            full_position=True,
        )

    def test_table_and_curve_come_out_together(self):
        self.assertEqual(len(self.at.dataframe), 1, "参数表格没出来")
        self.assertIsNotNone(self.box("净值曲线参数组"), "没找到「净值曲线参数组」下拉")
        self.assertEqual([h.value for h in self.at.subheader][-1][:4], "净值曲线", "净值曲线那一节没出来")

    def page_run(self) -> pd.DataFrame:
        """自己按页面那一轮的条件重跑一遍参数网格，用来比对

        网格和 config/strategy.yaml 里 Ma 的区间一致（min 10 / max 31 / step 1），
        页面和这里都走 run_backtrader。
        """
        return run_backtrader(
            to_backtrader_df(fake_market(None).df),
            StrategyBase(name="Ma", params={"maperiod": range(10, 31)}),
            self.expected_params(),
        )

    def best_of(self, par_df: pd.DataFrame) -> StrategyBase:
        """par_df 里年化收益最高的那组参数（页面默认选中的就是它）"""
        param_cols = list(par_df.columns[:-N_METRICS])
        return StrategyBase(
            name="Ma",
            params={col: int(par_df.loc[int(par_df["return"].idxmax()), col]) for col in param_cols},
        )

    def cards(self) -> dict:
        """净值曲线下面那排补充卡片：标签 -> 值

        st.metric 在 AppTest 里就是 at.metric（列不影响，还是按写的顺序排）。
        """
        return {metric.label: metric.value for metric in self.at.metric}

    def curve_chart(self) -> dict:
        """净值曲线那张图真正收到的 options

        st_pyecharts 是自定义组件，AppTest 里只有一个 UnknownElement，图表 JSON 在
        组件的 proto.json_args 里（`{"options": 图表本体, "height": ..., ...}`，见
        streamlit_echarts）。两张图按 series 名认：K 线有「日K」，曲线有
        「累计收益率(%)」。
        """
        for node in self.at.get("component_instance"):
            options = json.loads(node.proto.json_args)["options"]
            if display_name("cum_return") in [s.get("name") for s in options["series"]]:
                return options
        raise AssertionError("页面上没找到净值曲线那张图")

    def test_default_combo_is_the_best_one(self):
        """默认选中表格里年化收益率最高的那组

        写死 0 是没用的 —— 这条行情里最优落在第 19 行，得自己算一遍来比对。
        顺带钉住下拉里的说法：选项文字要跟表格的中文列名同一套（走 combo_label）。
        """
        par_df = self.page_run()
        best = int(par_df["return"].idxmax())
        param_cols = list(par_df.columns[:-N_METRICS])

        self.assertNotEqual(best, 0, "前置条件：这条行情里最优不该是第一行")
        self.assertEqual(self.box("净值曲线参数组").value, best, "默认没选中收益最高的那组")
        self.assertEqual(
            self.box("净值曲线参数组").options[best],
            combo_label(par_df.loc[best], param_cols),
            "下拉里的说法和表格里的列名对不上",
        )

    def test_picking_another_combo_keeps_the_table(self):
        """换一组参数看曲线，表格必须还在"""
        self.box("净值曲线参数组").set_value(1).run()

        self.assertEqual(list(self.at.exception), [])
        self.assertEqual(len(self.at.dataframe), 1, "换一组参数看曲线，表格被清掉了")
        self.assertEqual(self.box("净值曲线参数组").value, 1)

    def test_curve_carries_that_combo_trades(self):
        """曲线上的三角就是那一组参数的买卖点，和 K 线图上是同一批

        页面给的这行 wiring（draw_equity_curve(equity.curve, equity.trades)）掉了不会
        报错，只是安静地少一批三角 —— 所以只从图上验：自己把同一组参数再跑一遍，
        比对曲线那条 series 上的 markPoint 日期。
        """
        equity = run_equity_curve(
            to_backtrader_df(fake_market(None).df), self.best_of(self.page_run()), self.expected_params()
        )
        marks = self.curve_chart()["series"][0]["markPoint"]["data"]

        self.assertGreater(len(equity.trades), 0, "前置条件：这一轮得真有成交，否则测不出东西")
        self.assertEqual([m["coord"][0] for m in marks], list(equity.trades["date"]), "曲线上的买卖点和委托对不上")

    def test_metric_cards_describe_that_combo(self):
        """卡片上的七个数就是选中那组的数

        页面那行 wiring（metric_cards(equity.stats)）掉了不报错，只是少一排卡片；传错
        一组 stats 也只是安静地显示别人的数 —— 都只能从画出来的东西上验。自己按页面那
        一轮的条件再跑一遍，逐个对上（顺序也一起钉住：标签对调了同样是"显示别人的数"）。
        """
        stats = run_equity_curve(
            to_backtrader_df(fake_market(None).df), self.best_of(self.page_run()), self.expected_params()
        ).stats
        cards = self.cards()
        percent = f"{{:.{METRIC_PRECISION}f}}%"

        self.assertIsNotNone(stats.win_rate, "前置条件：这一轮得真有平仓，否则胜率是「—」")
        self.assertEqual(
            list(cards),
            ["年化收益率", "总收益", "最大回撤", "最高收益", "交易次数", "平均持仓", "胜率"],
            "卡片的标签或顺序变了",
        )
        self.assertEqual(cards["年化收益率"], percent.format(stats.annual_return))
        self.assertEqual(cards["总收益"], percent.format(stats.total_return))
        self.assertEqual(cards["最大回撤"], percent.format(stats.max_drawdown))
        self.assertEqual(cards["最高收益"], percent.format(stats.peak_return))
        self.assertEqual(cards["交易次数"], f"{stats.trade_count} 笔")
        self.assertEqual(cards["平均持仓"], f"{stats.avg_hold_days:.1f} 天")
        self.assertEqual(cards["胜率"], f"{stats.win_rate:.1f}%")

    def test_picking_another_combo_swaps_the_cards_too(self):
        """换一组参数，卡片跟着换成那一组的（不是钉死在默认那组上）"""
        par_df = self.page_run()
        param_cols = list(par_df.columns[:-N_METRICS])
        other = StrategyBase(name="Ma", params={col: int(par_df.loc[1, col]) for col in param_cols})
        expected = run_equity_curve(
            to_backtrader_df(fake_market(None).df), other, self.expected_params()
        ).stats
        before = self.cards()["年化收益率"]

        self.box("净值曲线参数组").set_value(1).run()

        self.assertEqual(list(self.at.exception), [])
        self.assertNotEqual(self.cards()["年化收益率"], before, "换了参数卡片纹丝不动")
        self.assertEqual(self.cards()["年化收益率"], f"{{:.{METRIC_PRECISION}f}}%".format(expected.annual_return))


# 只画卡片，不跑页面：要验的是"没有定义的两个数怎么显示"，而页面上那组行情（合成正弦）
# 一定有平仓 —— 用一个手搓的 CurveStats 直接把那条路走一遍
_CARDS_SCRIPT = """
import os, sys
os.chdir({root!r})
sys.path.insert(0, {root!r})
import backtrader_app
from utils.processing import CurveStats

backtrader_app.metric_cards(CurveStats(0.0, 0.0, 0.0, 0.0, 0, None, None))
""".format(
    root=_ROOT
)


class MetricCardsRenderTest(unittest.TestCase):
    """卡片上「没有定义」的两个数显示成「—」，不是 0

    胜率 0.0% 和"一笔都没平仓"读起来是两回事（前者像"每笔都亏"），所以数据层给的是
    None（见 CurveStats），渲染层必须把它变成「—」而不是拿 None 去 format —— 后者会
    直接抛 TypeError，页面整块挂掉。这条行情页面上碰不到（合成行情一定有成交）。
    """

    def setUp(self):
        self._cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self._cwd)

    def test_undefined_cards_show_a_dash(self):
        at = AppTest.from_string(_CARDS_SCRIPT)
        at.run()

        self.assertEqual(list(at.exception), [], "画卡片的时候抛异常了")
        cards = {metric.label: metric.value for metric in at.metric}
        self.assertEqual(cards["平均持仓"], "—")
        self.assertEqual(cards["胜率"], "—")
        self.assertEqual(cards["交易次数"], "0 笔")


class KlinePlacementTest(unittest.TestCase):
    """K 线的位置：取数完就在，而且一直在最上面

    这段布局单测看不见 —— 只能开页面才知道。它回归的是两件真发生过的事：

    1. K 线一度被挪到「净值曲线参数组」下拉之后（带子要按那一组参数算），于是**没点过
       「开始回测」就看不到任何走势图**，选完代码页面上一片空
    2. 挪回来不能靠"把渲染代码搬上去"：带子得等下面那次回测算完才拿得到。这里用的是
      占位符 —— `st.empty()` 建的坑位在页面顶部，内容最后才写进去。脚本里读起来是
      倒着的，所以要靠这条用例钉住"渲染出来确实是第一个"
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self.at = AppTest.from_string(_PAGE_SCRIPT)
        self.at.run()
        self.assertEqual(list(self.at.exception), [], "整页脚本自己抛异常了")

    def tearDown(self):
        os.chdir(self._cwd)
        page = sys.modules.get("backtrader_app")
        if page is not None:
            from monitor.scheduler import start_scheduler
            from utils.processing import gen_market_data

            page.start_scheduler = start_scheduler
            page.gen_market_data = gen_market_data

    def headings(self) -> list:
        return [h.value for h in self.at.subheader]

    def kline_caption(self) -> str:
        """K 线图下面那句说明

        侧边栏的 caption 也在这同一个列表里（「佣金 0 · 按可用资金全仓买入…」），
        按下标取会脆，所以按内容找。
        """
        for caption in self.at.caption:
            if "叠加线" in caption.value or "开始回测" in caption.value:
                return caption.value
        raise AssertionError(f"没找到 K 线的说明文字：{[c.value for c in self.at.caption]}")

    def test_kline_is_there_before_any_backtest(self):
        """还没点「开始回测」：K 线已经在最上面"""
        self.assertEqual(self.headings()[0][:4], "K 线图", "选完代码没看到 K 线")
        self.assertEqual(len(self.headings()), 2, f"没回测时不该有别的结果区：{self.headings()}")
        self.assertEqual(len(self.at.get("component_instance")), 1, "没回测时应该只有 K 线一张图")
        # 空的坑位建了不写就是一块空白，所以那张图必须有内容
        self.assertIn("开始回测", self.kline_caption(), "没回测时的说明文字不对")

    def test_band_appears_without_moving_the_kline(self):
        """点完「开始回测」：带子叠上去，但 K 线还在第一个，没被挤到表格下面去"""
        button = [b for b in self.at.button if b.label == "开始回测"]
        self.assertEqual(len(button), 1, "没找到「开始回测」按钮")
        button[0].click().run()

        self.assertEqual(list(self.at.exception), [])
        self.assertEqual(self.headings()[0][:4], "K 线图", "回测之后 K 线被挤到下面去了")
        self.assertEqual(self.headings()[-1][:4], "净值曲线", "净值曲线不在最后")
        self.assertEqual(len(self.at.get("component_instance")), 2, "回测之后应该是 K 线 + 净值曲线两张图")
        self.assertIn("叠加线", self.kline_caption(), "带子叠上去了，说明文字还是旧的")
