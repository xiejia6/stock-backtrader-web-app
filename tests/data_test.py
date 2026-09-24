"""行情取数的重试、证券代码规则、响应整形，以及后加的列在老库上的迁移

不联网：把 baostock 和 time.sleep 都换成假的，断言的是"失败后重试几次、什么时候
放弃、哪些错不该重试、代码拼成什么、响应怎么整形"，真实行情做不到确定性。
联网跑真实行情的是 tests/base_test.py 那一套。
"""

import datetime
import re
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from monitor import store
from utils import data
from utils.schemas import AkshareParams

# baostock 日线返回的一行长什么样。顺序就是 BS_FIELDS_DAILY 写的那个（date,open,
# high,low,close,volume,tradestatus），**故意写死、不从常量反推** —— 从常量反推的话，
# 字段串自己写错时假数据会跟着错，用例永远绿。写死之后，把 baostock 的顺序和东财的
# 顺序（日期,开盘,收盘,最高,最低…，收盘排在最高/最低前面）搞混就会当场露馅：
# 下面的值刻意各不相同，"最高不低于其它三个价"那条常识断言会拦住它。
DAILY_ROWS = [
    ["2024-01-02", "10.0", "10.6", "9.9", "10.5", "100000", "1"],
    ["2024-01-03", "10.5", "10.9", "10.4", "10.8", "120000", "1"],
]

# 周/月线少最后那列 tradestatus：带上它整个查询会被服务端拒掉（10004012）
WEEK_ROWS = [["2024-01-05", "10.0", "10.6", "9.9", "10.5", "500000"]]


class FakeResult:
    """假的结果集，用法和 baostock 的 ResultData 一致

    被测代码是 `while result.next(): rows.append(result.get_row_data())`，
    所以 next() 要推进游标、get_row_data() 取当前行（和真实实现一样取"上一行"）。
    """

    def __init__(self, rows: list = None, error_code: str = "0", error_msg: str = "", code: str = ""):
        self.rows = list(rows or [])
        self.error_code = error_code
        self.error_msg = error_msg
        # 响应里回的证券代码。真实接口连 0 行的响应也会如实回显请求的那个，
        # 只有连接被污染时才会是别的标的 —— 见 utils/data._query_rows 里那条校验。
        # declared_code 留空表示"由假接口回显请求的代码"，显式给了就一直是它。
        self.declared_code = code
        self.code = code
        self._cursor = 0

    def next(self) -> bool:
        if self._cursor >= len(self.rows):
            return False
        self._cursor += 1
        return True

    def get_row_data(self) -> list:
        return self.rows[self._cursor - 1]

    def fresh(self, echo_code: str = "") -> "FakeResult":
        """同内容的一份新响应，游标从头开始

        真实接口每查询一次都会重新解析出一份 ResultData，游标自然是新的。直接复用
        同一个对象的话，第二次查询的 next() 立刻返回 False —— 会**静默变成"没数据"**，
        让"连查两次"的用例测了个空（这个坑是变异验证挖出来的：把名称缓存关掉，
        用例照样绿，因为第二次取数压根没走到查名字那一步）。

        echo_code 是这次请求的代码，declared_code 留空时用它回显。
        """
        return FakeResult(self.rows, self.error_code, self.error_msg, self.declared_code or echo_code)


class FakeBaostock:
    """按脚本依次返回或抛出的假 baostock

    kline_outcomes 的每一项对应一次 K 线查询：是 Exception 就抛，是 FakeResult 就返回。
    最后一项会被重复使用，所以 [报错] 就是"一直报错"，[报错, 结果] 是"错一次再成功"。

    顺手记下每次查询的实参：代码拼得对不对、周期/复权翻得对不对、字段串按频率选的
    哪一套、名称是不是**另外**打的一次接口，都是被测对象。
    """

    def __init__(self, kline_outcomes: list, name: str = "平安银行"):
        self.kline_outcomes = list(kline_outcomes)
        self.name = name
        self.calls = 0  # K 线查询次数
        self.logins = 0
        self.login_timeout = None  # 登录那一刻 socket 的默认超时
        self.kline_queries: list = []
        self.basic_queries: list = []

    def login(self, user_id="anonymous", password="123456"):
        self.logins += 1
        # 记下此刻新建 socket 会拿到的默认超时。被测代码是"临时设上、登录完还原"，
        # 所以只有在 login 里面看才看得到
        self.login_timeout = socket.getdefaulttimeout()
        return FakeResult()

    def query_history_k_data_plus(
        self, code, fields, start_date=None, end_date=None, frequency="d", adjustflag="3"
    ):
        self.calls += 1
        self.kline_queries.append(
            {
                "code": code,
                "fields": fields,
                "start_date": start_date,
                "end_date": end_date,
                "frequency": frequency,
                "adjustflag": adjustflag,
            }
        )
        outcome = self.kline_outcomes[0] if len(self.kline_outcomes) == 1 else self.kline_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        # 交出去的必须是一份新响应（游标不能用上一位剩下的，见 FakeResult.fresh），
        # 并把请求的代码原样回显进去 —— 真实接口连 0 行的响应也是这么做的
        return outcome.fresh(echo_code=code)

    def query_stock_basic(self, code=""):
        self.basic_queries.append(code)
        if self.name is None:
            # 真实接口查不到时也是 error_code != "0" + 空结果集，不是抛异常
            return FakeResult(error_code="10002007", error_msg="网络接收错误。")
        return FakeResult(rows=[[code, self.name, "1991-04-03", "", "1", "1"]])

    def last_query(self) -> dict:
        return self.kline_queries[-1]


def make_params(symbol: str = "000001", **overrides) -> AkshareParams:
    fields = {
        "symbol": symbol,
        "period": "daily",
        "start_date": "20230101",
        "end_date": "20251231",
        "adjust": "qfq",
    }
    fields.update(overrides)
    return AkshareParams(**fields)


def kline_result(rows: list = None, code: str = "") -> FakeResult:
    """接口正常返回的样子。code 留空 = 由假接口回显请求的那个代码"""
    return FakeResult(rows=DAILY_ROWS if rows is None else rows, code=code)


def no_data_result() -> FakeResult:
    """这个代码没行情时接口的样子：error_code 是 0、但一行数据都没有

    和"网络坏了"必须分得开：前者是结论（不该重试），后者要重试。
    """
    return FakeResult(rows=[])


def network_error() -> FakeResult:
    """网络断掉时 baostock 的形态：**不抛异常**，返回 error_code != "0" + 空结果集

    真实的调用链是 send_msg 把所有异常（含 socket 超时）都吞掉、返回 None，然后
    baostock/security/history.py 把 None 翻成 BSERR_RECVSOCK_FAIL（10002007
    网络接收错误）。这里按同一个形态造 —— 造成异常的话测的就是另一条路了。
    """
    return FakeResult(rows=[], error_code="10002007", error_msg="网络接收错误。")


class DataTestCase(unittest.TestCase):
    """把模块级的会话状态也存起来，免得用例之间互相影响"""

    def setUp(self):
        self._original_bs = data.bs
        self._original_time = data.time
        self._original_logged_in = data._bs_logged_in
        self.fake_time = FakeTime()
        data.time = self.fake_time
        # 会话是模块级的全局状态，不清的话上一个用例的登录标记会漏到下一个
        data._bs_logged_in = False
        data._NAME_CACHE.clear()

    def tearDown(self):
        data.bs = self._original_bs
        data.time = self._original_time
        data._bs_logged_in = self._original_logged_in
        data._NAME_CACHE.clear()

    def install(self, fake: FakeBaostock) -> FakeBaostock:
        data.bs = fake
        return fake


class FakeTime:
    """记下 sleep 了多久，别让测试真的等"""

    def __init__(self):
        self.slept: list = []

    def sleep(self, seconds):
        self.slept.append(seconds)


class FetchRetryTest(DataTestCase):
    """fetch_market_data 的重试行为"""

    def test_retries_then_succeeds(self):
        """取数失败要重试，重试成功就不该把异常抛给调用方"""
        fake = self.install(FakeBaostock([network_error(), network_error(), kline_result()]))

        market = data.fetch_market_data(make_params())

        self.assertEqual(fake.calls, 3)
        self.assertEqual(len(market.df), 2)
        self.assertEqual(list(market.df.columns), list(data.BT_COLUMNS))
        # 退避是分钟级、逐次翻倍：1 分钟、2 分钟
        self.assertEqual(self.fake_time.slept, [60, 120])

    def test_backoff_is_minute_scale_and_doubles(self):
        """退避要按分钟走，而且逐次翻倍

        想改成秒级就把 FETCH_BACKOFF 调小，那会让这条用例红，是有意为之。
        """
        delays = [data.retry_delay(n) for n in range(1, data.FETCH_ATTEMPTS)]

        self.assertEqual(delays, [60, 120, 240])
        for earlier, later in zip(delays, delays[1:]):
            self.assertEqual(later, earlier * 2)
        # 全部以分钟计 —— 改回秒级就是把这个用例打红
        self.assertTrue(all(d >= 60 for d in delays), f"退避不该低于一分钟：{delays}")

    def test_gives_up_after_max_attempts(self):
        """重试到顶还是失败，要把异常抛出去

        抛出去而不是返回空表：空表在调用方那里等于"这个股票没数据"，
        会把网络故障说成代码写错了。
        """
        fake = self.install(FakeBaostock([network_error()]))

        with self.assertRaises(data.BaostockError):
            data.fetch_market_data(make_params())

        self.assertEqual(fake.calls, data.FETCH_ATTEMPTS)
        self.assertEqual(len(self.fake_time.slept), data.FETCH_ATTEMPTS - 1)

    def test_page_path_does_not_retry(self):
        """网页侧 attempts=1：一次不成就抛，不睡不退避

        重试是给没人守着的定时任务用的。页面上用户就在跟前，与其让他盯 7 分钟
        转圈，不如让他自己再点一下。
        """
        fake = self.install(FakeBaostock([network_error()]))

        with self.assertRaises(data.BaostockError):
            data.fetch_market_data(make_params(), attempts=data.PAGE_ATTEMPTS)

        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_page_attempts_is_one(self):
        """网页那个常量本身就是"不重试"，别被改成 2 以上"""
        self.assertEqual(data.PAGE_ATTEMPTS, 1)

    def test_error_code_becomes_a_retryable_error(self):
        """error_code != "0" 必须转成异常

        baostock 失败时**不抛异常**，只给一个非 0 的 error_code 外加空结果集。
        不转的话"网络坏了"会被下游当成"这个代码没行情"静默吞掉 —— 那正是当初
        515080 在页面上一直显示"没取到数据"、却没人知道是接口坏了的成因。
        """
        fake = self.install(FakeBaostock([network_error()]))

        with self.assertRaises(data.BaostockError) as caught:
            data.fetch_market_data(make_params())

        self.assertIn("10002007", str(caught.exception))
        self.assertIsInstance(caught.exception, data.RETRYABLE_ERRORS)
        self.assertEqual(fake.calls, data.FETCH_ATTEMPTS)

    def test_broken_response_is_retried(self):
        """响应只有半截时 baostock 自己解析响应的地方会越界，那也要能重试

        它的解析代码（body_arr[7] 之类）没有保护，半截响应会抛 IndexError 出来。
        这既不是我们的参数错、也不是"没数据"，是这条连接不可信了，该换连接重来。
        """
        fake = self.install(FakeBaostock([IndexError("list index out of range"), kline_result()]))

        market = data.fetch_market_data(make_params())

        self.assertEqual(len(market.df), 2)
        self.assertEqual(fake.calls, 2)
        self.assertEqual(self.fake_time.slept, [60])

    def test_changed_field_count_is_not_retried(self):
        """接口字段数变了，重试几次只是把同一个错误拖慢几倍

        行长短于字段数时构造 DataFrame 就会抛 ValueError，这里刻意不兼容
        （见 data._to_market_data），让它当场炸掉而不是安静地错下去。
        """
        fake = self.install(FakeBaostock([kline_result(rows=[["1", "2", "3"]])]))

        with self.assertRaises(ValueError):
            data.fetch_market_data(make_params())

        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_no_data_means_no_data_not_an_error(self):
        """error_code 是 0 但一行没有 = 结论，不该重试也不该抛"""
        fake = self.install(FakeBaostock([no_data_result()]))

        market = data.fetch_market_data(make_params())

        self.assertTrue(market.df.empty)
        self.assertEqual(market.name, "")
        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_timeout_is_used_for_the_socket(self):
        """超时要真的用上

        baostock 自己建 socket 时不带超时，而它收包是 `while True: recv(8192)`，
        对端断开时 recv 返回空字节也不会退出 —— 一次卡住的连接就能把
        APScheduler 的工作线程永久钉住。socket.setdefaulttimeout 只影响之后新建的
        socket，所以必须赶在登录（也就是建连接）之前设上。
        """
        params = make_params(timeout=7.5)
        fake = self.install(FakeBaostock([kline_result()]))

        data.fetch_market_data(params)

        self.assertEqual(fake.login_timeout, 7.5)

    def test_socket_default_timeout_is_restored(self):
        """设完要还原，别把进程的全局默认值一直改着去波及别的库"""
        before = socket.getdefaulttimeout()

        with data._socket_timeout(7.5):
            self.assertEqual(socket.getdefaulttimeout(), 7.5)

        self.assertEqual(socket.getdefaulttimeout(), before)

    def test_failed_read_drops_the_session(self):
        """读到出错必须换连接

        baostock 的收包是"读到结束分隔符为止"，读到一半失败时那条响应剩下的字节
        还留在接收缓冲区里。再拿同一条 socket 查，就会读到上一次响应的残片 ——
        残片恰好完整时什么错都不报，只是**安静地拿回别的标的的行情**（实测查
        515080 拿回了贵州茅台的 662 根 K 线）。所以失败后必须重新登录换 socket。
        """
        fake = self.install(FakeBaostock([network_error(), kline_result()]))

        with self.assertRaises(data.BaostockError):
            data.fetch_market_data(make_params(), attempts=1)

        self.assertFalse(data._bs_logged_in, "失败之后还留着旧连接，下次会读到上一条响应的残片")

        # 而且下一次取数要真的重新登录（bs.login() 每次都会新建 socket 并替换掉
        # default_socket，所以"重新登录"就等于"丢掉那条脏连接"）
        market = data.fetch_market_data(make_params())

        self.assertEqual(len(market.df), 2)
        self.assertEqual(fake.logins, 2, "第二次取数应当重新登录换一条新连接")

    def test_response_for_another_symbol_is_rejected(self):
        """响应里的代码不是要的那只 -> 当场报错

        这是"残片恰好完整"那条路唯一的抓手：它不报错、行数日期都正常，
        唯一露馅的就是响应里回显的代码属于上一只标的。
        """
        fake = self.install(FakeBaostock([kline_result(code="sh.600519")]))

        with self.assertRaises(data.BaostockError) as caught:
            data.fetch_market_data(make_params("515080"), attempts=1)

        self.assertIn("sh.600519", str(caught.exception))
        self.assertFalse(data._bs_logged_in)
        self.assertEqual(fake.calls, 1)

    def test_zero_row_response_still_echoes_the_code(self):
        """0 行的响应也会如实回显请求的代码，所以上面那条校验不会把"没数据"误判成出错

        真实接口确认过：查 sh.510300 的 2023 年（没数据）一样回 code='sh.510300'。
        """
        fake = self.install(FakeBaostock([no_data_result()]))

        market = data.fetch_market_data(make_params("515080"))

        self.assertTrue(market.df.empty)
        self.assertEqual(fake.last_query()["code"], "sh.515080")


class BaostockCodeTest(DataTestCase):
    """代码 -> sh./sz. 前缀，以及周期/复权/起始日的换算"""

    def fetch(self, symbol: str = "000001", **overrides):
        params = make_params(symbol, **overrides)
        # 行宽必须跟着频率走：周/月线的字段串少一列，拿日线的行去配会当场 ValueError
        rows = DAILY_ROWS if params.period == "daily" else WEEK_ROWS
        fake = self.install(FakeBaostock([kline_result(rows=rows)], name=f"{symbol} 的名字"))
        return fake, data.fetch_market_data(params)

    def test_market_prefix_by_leading_digit(self):
        """6/5/9 开头是沪，0/1/2/3 开头是深

        前缀拼错的表现是"这只票没数据"，不会报参数错 —— 拼错一位就悄悄换成了
        另一个代码，所以这些品种逐个钉住。
        """
        for symbol, expected in [
            ("600519", "sh.600519"),  # 沪主板
            ("688981", "sh.688981"),  # 科创板
            ("515080", "sh.515080"),  # 沪市 ETF
            ("510300", "sh.510300"),  # 沪市 ETF
            ("900901", "sh.900901"),  # 沪市 B 股
            ("000001", "sz.000001"),  # 深主板
            ("300750", "sz.300750"),  # 创业板
            ("159915", "sz.159915"),  # 深市 ETF
            ("200011", "sz.200011"),  # 深市 B 股
        ]:
            with self.subTest(symbol=symbol):
                self.assertEqual(data._bs_code(symbol), expected)

    def test_beijing_exchange_is_refused_loudly(self):
        """北交所 baostock 不支持（只认 sh./sz.），要当场说清楚

        不许悄悄回落到别的数据源：同一个代码换一个源，拿回来的可能根本是另一个标的。
        920xxx 单独列出来：它是北交所的新号段，只按首位判会当成沪市的票发出去，
        服务端回一句"代码未标识sh或sz"，用户看到的是个莫名其妙的接口错误。
        """
        for symbol in ("430047", "830799", "920001"):
            with self.subTest(symbol=symbol):
                with self.assertRaises(ValueError) as caught:
                    data.fetch_market_data(make_params(symbol))

                self.assertIn(symbol, str(caught.exception))

    def test_unknown_segment_is_refused_too(self):
        """认不出来的号段也拒绝，不猜前缀

        宁可报"这只票取不到"，也不要猜一个市场号把请求发出去 —— 猜错拿回来的
        可能是完全另一个标的的数据。
        """
        with self.assertRaises(ValueError) as caught:
            data._bs_code("777777")

        self.assertIn("777777", str(caught.exception))

    def test_period_is_mapped(self):
        """daily/weekly/monthly -> d/w/m"""
        for period, expected in [("daily", "d"), ("weekly", "w"), ("monthly", "m")]:
            with self.subTest(period=period):
                fake, _ = self.fetch(period=period)

                self.assertEqual(fake.last_query()["frequency"], expected)

    def test_adjust_is_mapped_without_inverting(self):
        """复权标志：1 是后复权、2 是前复权、3 是不复权

        **和东财的 fqt 正好相反**（那边 1 前、2 后、0 无）。翻错了接口不报错，
        只会安静地给错数据，所以三个值逐个钉住。
        """
        for adjust, expected in [("qfq", "2"), ("hfq", "1"), ("", "3")]:
            with self.subTest(adjust=adjust):
                fake, _ = self.fetch(adjust=adjust)

                self.assertEqual(fake.last_query()["adjustflag"], expected)

    def test_fields_differ_by_frequency(self):
        """tradestatus 只有日线认

        周/月线带上它，整个查询会被服务端拒掉（10004012 周线指标参数传入错误），
        是"整条查询失败"而不是"忽略这一列"，所以字段串必须分两套。
        """
        daily, _ = self.fetch(period="daily")
        weekly, _ = self.fetch(period="weekly")

        self.assertIn("tradestatus", daily.last_query()["fields"])
        self.assertNotIn("tradestatus", weekly.last_query()["fields"])

    def test_week_rows_have_no_tradestatus_column(self):
        """周线的响应少一列，整形时不能去找 tradestatus"""
        params = make_params(period="weekly")
        fake = self.install(FakeBaostock([FakeResult(rows=WEEK_ROWS, code="sz.000001")], name="平安银行"))

        market = data.fetch_market_data(params)

        self.assertEqual(len(market.df), 1)
        self.assertEqual(list(market.df.columns), list(data.BT_COLUMNS))
        self.assertEqual(fake.last_query()["fields"], data.BS_FIELDS_WEEK_MONTH)

    def test_dates_are_converted_to_iso(self):
        """项目内部存的是 20230101 这种紧凑格式，接口要的是 2023-01-01"""
        fake, _ = self.fetch(start_date="20230101", end_date="20251231")

        self.assertEqual(fake.last_query()["start_date"], "2023-01-01")
        self.assertEqual(fake.last_query()["end_date"], "2025-12-31")

    def test_etf_start_date_is_clamped(self):
        """ETF 要 2020 年的数据，实际只能从 2026-01-05 开始

        baostock 的 ETF 数据集边界就是 2026-01-05（三种独立方式验证过，见
        data.ETF_DATA_START）。更早的区间它不报错、只返回 0 行，会落进"这个代码
        没行情"的分支、看起来像代码写错，所以这里夹紧到能取到的那一段。
        """
        fake, _ = self.fetch("515080", start_date="20200101")

        self.assertEqual(fake.last_query()["start_date"], "2026-01-05")
        self.assertEqual(data.ETF_DATA_START, "20260105")

    def test_etf_clamp_does_not_move_a_later_start(self):
        """本来就在边界之后的起始日不该被动"""
        fake, _ = self.fetch("515080", start_date="20260301")

        self.assertEqual(fake.last_query()["start_date"], "2026-03-01")

    def test_stocks_are_not_clamped(self):
        """个股有完整历史，夹紧只针对 ETF"""
        fake, _ = self.fetch("000001", start_date="20200101")

        self.assertEqual(fake.last_query()["start_date"], "2020-01-01")

    def test_date_column_normalized_to_date(self):
        """接口给的是字符串日期，出口统一成 date，下游不必猜"""
        _, market = self.fetch()

        self.assertIsInstance(market.df["日期"].iloc[0], datetime.date)


class MarketDataShapeTest(DataTestCase):
    """响应怎么整形：停牌日、成交量单位、标的名"""

    def test_kline_row_is_split_by_field_name(self):
        """一行要按字段名拆开，顺序抄错必须当场露馅

        baostock 的顺序是 `date,open,high,low,close,volume`，而**东财是
        `日期,开盘,收盘,最高,最低,成交量`（收盘排在最高/最低前面）**。抄混了不会
        报错，只会安静地画出一条最高价低于最低价的 K 线，所以这里连字段内容和
        它们之间的常识关系一起断言。
        """
        self.install(FakeBaostock([kline_result()]))

        first = data.fetch_market_data(make_params()).df.iloc[0]

        self.assertEqual(first["开盘"], 10.0)
        self.assertEqual(first["最高"], 10.6)
        self.assertEqual(first["最低"], 9.9)
        self.assertEqual(first["收盘"], 10.5)
        # 行情的底线：最高价不低于其它三个价，最低价不高于其它三个价
        self.assertGreaterEqual(first["最高"], max(first["开盘"], first["收盘"], first["最低"]))
        self.assertLessEqual(first["最低"], min(first["开盘"], first["收盘"], first["最高"]))

    def test_suspended_days_are_dropped(self):
        """停牌日要滤掉

        baostock **会给停牌的 bar**（开高低收都等于前一交易日收盘、成交量为 0），
        东财则直接不给这根。留着会让均线被一串平盘 bar 拖平，所以按 tradestatus
        滤掉，与原来的口径对齐。
        """
        rows = [
            ["2024-01-02", "10.0", "10.6", "9.9", "10.5", "100000", "1"],
            ["2024-01-03", "10.5", "10.5", "10.5", "10.5", "0", "0"],  # 停牌
            ["2024-01-04", "10.6", "10.9", "10.4", "10.8", "120000", "1"],
        ]
        self.install(FakeBaostock([kline_result(rows=rows)]))

        df = data.fetch_market_data(make_params()).df

        self.assertEqual(len(df), 2)
        self.assertEqual([str(d) for d in df["日期"]], ["2024-01-02", "2024-01-04"])
        self.assertNotIn(0, list(df["成交量"]))

    def test_all_suspended_rows_yield_an_empty_frame(self):
        """整段都在停牌 = 没数据，不该给一份空壳 DataFrame"""
        rows = [["2024-01-02", "10.0", "10.0", "10.0", "10.0", "0", "0"]]
        self.install(FakeBaostock([kline_result(rows=rows)]))

        market = data.fetch_market_data(make_params())

        self.assertTrue(market.df.empty)
        self.assertEqual(market.name, "")

    def test_volume_is_converted_from_shares_to_lots(self):
        """成交量要除以 100

        baostock 的单位是**股**，东财是**手**（实测 baostock 的 amount/volume
        等于股价）。不换算的话页面上的成交量和已有回测记录会突然大 100 倍。
        """
        self.install(FakeBaostock([kline_result()]))

        df = data.fetch_market_data(make_params()).df

        self.assertEqual(df["成交量"].iloc[0], 1000.0)  # 100000 股 = 1000 手
        self.assertEqual(df["成交量"].iloc[1], 1200.0)
        self.assertEqual(data.SHARES_PER_LOT, 100)

    def test_name_needs_its_own_request(self):
        """标的名不在 K 线响应里，是**另外**打的一次 query_stock_basic

        页面把 name 显示在 K 线图上方。这里的每一行都对应一次真实的网络往返，
        单独钉住是为了让"又给每次取数加了一次请求"这件事是可见的。
        """
        fake = self.install(FakeBaostock([kline_result()], name="平安银行"))

        market = data.fetch_market_data(make_params())

        self.assertEqual(market.name, "平安银行")
        self.assertEqual(fake.calls, 1, "K 线应该只查一次")
        self.assertEqual(fake.basic_queries, ["sz.000001"])

    def test_name_is_fetched_once_then_cached(self):
        """同一只标的的名字只查一次"""
        fake = self.install(FakeBaostock([kline_result()], name="平安银行"))

        data.fetch_market_data(make_params())
        data._bs_logged_in = False  # 模拟又过了很久/重登录，缓存仍该有效
        data.fetch_market_data(make_params())

        self.assertEqual(fake.basic_queries, ["sz.000001"])
        self.assertEqual(fake.calls, 2)

    def test_no_kline_rows_skips_the_name_lookup(self):
        """没数据就直接罢手：这时候去查名字只是白打一次接口"""
        fake = self.install(FakeBaostock([no_data_result()]))

        market = data.fetch_market_data(make_params())

        self.assertTrue(market.df.empty)
        self.assertEqual(fake.basic_queries, [])

    def test_name_failure_does_not_break_the_fetch(self):
        """名字查不到只是标题回落到「K 线图」，K 线本身照常给"""
        fake = self.install(FakeBaostock([kline_result()], name=None))

        market = data.fetch_market_data(make_params())

        self.assertEqual(len(market.df), 2)
        self.assertEqual(market.name, "")

    def test_name_failure_does_not_poison_the_next_query(self):
        """查名字读到出错时也要换连接

        实测里 515080 变成贵州茅台走的就是这条路：名称查询超时 -> 那条 socket
        的缓冲区里留着残片 -> 紧接着的 K 线查询读到了它。名字查不到可以忍，
        但这个副作用不能留。
        """
        fake = self.install(FakeBaostock([kline_result()], name=None))

        data.fetch_market_data(make_params())

        self.assertFalse(data._bs_logged_in)

    def test_backtrader_df_has_datetime_index(self):
        """取数之后的规范化仍要产出英文列名 + DatetimeIndex"""
        self.install(FakeBaostock([kline_result()]))

        df = data.to_backtrader_df(data.fetch_market_data(make_params()).df)

        self.assertEqual(list(df.columns), ["date", "open", "close", "high", "low", "volume"])
        self.assertIsInstance(df.index, pd.DatetimeIndex)

    def test_login_happens_once_across_queries(self):
        """登录只做一次，之后复用同一条连接

        baostock 用的是进程级全局 socket，登录是全局状态；每查一次就重登既慢
        又没必要。
        """
        fake = self.install(FakeBaostock([kline_result()]))

        data.fetch_market_data(make_params())
        data.fetch_market_data(make_params("600519"))

        self.assertEqual(fake.logins, 1)


class RecipientsTest(unittest.TestCase):
    """收件人绑在任务上"""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._original_db = store.DEFAULT_DB_PATH
        store.DEFAULT_DB_PATH = Path(self._tmpdir.name) / "monitor.db"
        store._initialized.clear()
        store.init_db()

    def tearDown(self):
        store.DEFAULT_DB_PATH = self._original_db
        store._initialized.clear()
        self._tmpdir.cleanup()

    def test_job_recipients_roundtrip(self):
        """任务自己的收件人要能存下来读回去"""
        from monitor.schemas import JobConfig

        job_id = store.save_job(
            JobConfig(name="平安银行", symbol="000001", strategy="Ma", recipients=["a@x.com", "b@x.com"])
        )

        self.assertEqual(store.get_job(job_id).recipients, ["a@x.com", "b@x.com"])

    def test_job_recipients_override_global(self):
        """任务填了收件人就用任务的，没填才回退到全局默认"""
        from monitor.notify import resolve_recipients
        from monitor.schemas import JobConfig, SmtpConfig

        smtp = SmtpConfig(host="smtp.test", username="u@x.com", recipients=["default@x.com"])
        own = JobConfig(name="a", symbol="000001", recipients=["own@x.com"])
        fallback = JobConfig(name="b", symbol="000001")

        self.assertEqual(resolve_recipients(own, smtp), ["own@x.com"])
        self.assertEqual(resolve_recipients(fallback, smtp), ["default@x.com"])

    def test_server_ready_ignores_recipients(self):
        """发信服务器侧的就绪判断不看收件人 —— 收件人可能由任务提供"""
        from monitor.schemas import SmtpConfig

        self.assertTrue(SmtpConfig(host="smtp.test", username="u@x.com").server_ready)
        self.assertFalse(SmtpConfig(host="smtp.test").server_ready)
        self.assertFalse(SmtpConfig(username="u@x.com").server_ready)


class MigrationTest(unittest.TestCase):
    """老库要能补上后加的列"""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = Path(self._tmpdir.name) / "old.db"
        self._original_db = store.DEFAULT_DB_PATH
        store.DEFAULT_DB_PATH = self.db
        store._initialized.clear()

    def tearDown(self):
        store.DEFAULT_DB_PATH = self._original_db
        store._initialized.clear()
        self._tmpdir.cleanup()

    def make_old_db(self) -> None:
        """造一个"加 recipients 之前"的库

        这里必须直接用 sqlite3，不能用 store.connect()：后者会顺手建表，
        新表里已经有 recipients 列，就造不出"老库"了。
        """
        old_schema = re.sub(r"\n\s*recipients\s+TEXT[^\n]*,", "", store.SCHEMA)
        self.assertNotIn("recipients", old_schema, "构造老库失败：SCHEMA 里的 recipients 行没被摘掉")

        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(old_schema)
            conn.execute(
                "INSERT INTO jobs (name, enabled, symbol, period, adjust, strategy, params, cron, notify_mode,"
                " lookback_days, created_at, updated_at)"
                " VALUES ('老任务', 1, '600519', 'daily', 'qfq', 'Ma', '{\"maperiod\": 15}',"
                " '30 15 * * 1-5', 'signal', 500, '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
            )
            conn.commit()
        finally:
            conn.close()

    def test_old_db_gets_new_column(self):
        """老库读得动，且新列有默认值，不该报 no such column"""
        self.make_old_db()

        jobs = store.list_jobs()

        self.assertEqual([j.name for j in jobs], ["老任务"])
        self.assertEqual(jobs[0].recipients, [])
        self.assertEqual(jobs[0].params, {"maperiod": 15})

    def test_migration_is_idempotent(self):
        """重复初始化不该因为列已存在而报错"""
        self.make_old_db()

        store.init_db()
        store.init_db()
        store._initialized.clear()
        store.init_db()

        self.assertEqual(len(store.list_jobs()), 1)

    def test_migrated_row_can_be_updated(self):
        """补列之后，老记录照样能改"""
        self.make_old_db()
        job = store.list_jobs()[0]

        job.recipients = ["new@x.com"]
        store.save_job(job)

        self.assertEqual(store.get_job(job.id).recipients, ["new@x.com"])


if __name__ == "__main__":
    unittest.main()
