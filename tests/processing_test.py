"""页面侧的三处行为：回测指标列要能格式化、取数不重试且空表不进缓存、重试按钮真重新拉

不联网：用合成行情跑真实的 backtrader，断言的是"页面拿到的 par_df 能直接
style.format"。这类问题的表现是页面整块表格渲染不出来，只有跑一遍才知道。

取数那部分桩在 utils.processing.fetch_market_data 上（不是更下层的 baostock）：
要断言的是"网页用几次尝试去调它"，桩在下面就看不出这个参数了。

重试按钮那部分跑真的 AppTest（内存里的 Streamlit 脚本运行器）：它要验的正是
"点了之后当轮就重新发请求"，而这件事完全取决于 on_click 回调跑在脚本体之前 ——
换成人肉读代码是看不出来的。
"""

import datetime
import math
import os
import unittest

import pandas as pd
from streamlit.testing.v1 import AppTest

from utils import processing
from utils.data import FETCH_ATTEMPTS, MarketData, to_backtrader_df
from utils.labels import N_METRICS
from utils.processing import LOT_SIZE, _cached_market_data, full_position_cash, run_backtrader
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
""".format(root=_ROOT)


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

    def bt(self, **overrides) -> BacktraderParams:
        base = dict(
            start_date=datetime.date(2024, 1, 1),
            end_date=datetime.date(2024, 12, 31),
            start_cash=100000,
            commission_fee=0.0003,
            stake=100,
        )
        return BacktraderParams(**{**base, **overrides})

    def test_full_position_deploys_far_more_capital(self):
        fixed = run_backtrader(self.df, self.strategy, self.bt(full_position=False))
        full = run_backtrader(self.df, self.strategy, self.bt(full_position=True))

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
        broke = run_backtrader(self.df, self.strategy, self.bt(start_cash=100, full_position=True))

        self.assertNotEqual(broke["return"].iloc[0], 0.0, "本金买不起一手就一笔都不成交了")
        self.assertNotEqual(broke["dd"].iloc[0], 0.0, "没成交就没有回撤 —— 这条也在报「一笔都没成交」")

    def test_detailed_mode_keeps_the_capital_you_typed(self):
        """兜底只管「详细模式」关着那一档；打开时填多少就是多少

        那一档本金和股数都是用户自己填的，"不够一手"是他填出来的结果，不该被悄悄改掉
        —— 改了的话页面上那个数就成了摆设。侧边栏「初始资金」的 help 里也写了这件事。
        """
        fixed = run_backtrader(self.df, self.strategy, self.bt(start_cash=100, full_position=False))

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
