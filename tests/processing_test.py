"""页面侧的两处行为：回测指标列要能格式化，取数不重试且空表不进缓存

不联网：用合成行情跑真实的 backtrader，断言的是"页面拿到的 par_df 能直接
style.format"。这类问题的表现是页面整块表格渲染不出来，只有跑一遍才知道。

取数那部分桩在 utils.processing.fetch_market_data 上（不是更下层的 requests）：
要断言的是"网页用几次尝试去调它"，桩在下面就看不出这个参数了。
"""

import datetime
import unittest

import pandas as pd

from utils import processing
from utils.data import FETCH_ATTEMPTS, MarketData
from utils.labels import N_METRICS
from utils.processing import _cached_market_data, run_backtrader
from utils.schemas import AkshareParams, BacktraderParams, StrategyBase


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

    桩掉的是 utils.processing.fetch_market_data 而不是 requests：这里要断言的恰好是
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
