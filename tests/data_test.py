"""行情取数的重试、secid 规则与超时，以及后加的列在老库上的迁移

不联网：把 requests 和 time.sleep 都换成假的，断言的是"失败后重试几次、什么时候
放弃、哪些错不该重试、请求的 secid 拼成什么"，真实行情做不到确定性。
"""

import datetime
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd
import requests

from monitor import store
from utils import data
from utils.schemas import AkshareParams

# 接口实际返回的一行长什么样：11 个字段，逗号隔开（见 data.KLINE_ALL_FIELDS）
KLINE_ROWS = [
    "2024-01-02,10.0,10.5,10.6,9.9,1000,1000000,1.0,1.2,0.1,0.5",
    "2024-01-03,10.5,10.8,10.9,10.4,1200,1200000,1.1,1.3,0.2,0.6",
]


class FakeResponse:
    """假响应。payload 是 Exception 时 .json() 就抛它（错误页就是这样）"""

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeRequests:
    """按脚本依次返回或抛出的假 requests

    outcomes 里最后一项会被重复使用，所以 [报错] 就是"一直报错"，
    [报错, 报错, 响应] 是"错两次再成功"。

    顺手记下每次请求的参数：secid 拼得对不对、超时有没有真的传下去，
    都是被测对象。
    """

    def __init__(self, outcomes: list):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.url: str = ""
        self.params: dict = {}
        self.timeout = None

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        self.url = url
        self.params = params or {}
        self.timeout = timeout
        outcome = self.outcomes[0] if len(self.outcomes) == 1 else self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeTime:
    """记下 sleep 了多久，别让测试真的等"""

    def __init__(self):
        self.slept: list = []

    def sleep(self, seconds):
        self.slept.append(seconds)


def make_params(symbol: str = "000001") -> AkshareParams:
    return AkshareParams(symbol=symbol, period="daily", start_date="20230101", end_date="20251231", adjust="qfq")


def kline_payload(name: str = "平安银行", klines: list = None) -> FakeResponse:
    """接口正常返回的样子"""
    return FakeResponse(
        {"rc": 0, "data": {"code": "000001", "name": name, "klines": KLINE_ROWS if klines is None else klines}}
    )


def no_data_payload() -> FakeResponse:
    """代码不存在时接口返回的样子（data 是 null）"""
    return FakeResponse({"rc": 0, "data": None})


def remote_disconnected() -> Exception:
    """用户实际遇到的那个异常，逐字构造"""
    return requests.exceptions.ConnectionError(
        "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"
    )


class FetchRetryTest(unittest.TestCase):
    """fetch_market_data 的重试行为"""

    def setUp(self):
        self._original_requests = data.requests
        self._original_time = data.time
        self.fake_time = FakeTime()
        data.time = self.fake_time

    def tearDown(self):
        data.requests = self._original_requests
        data.time = self._original_time

    def test_retries_then_succeeds(self):
        """连不上要重试，重试成功就不该把异常抛给调用方"""
        fake = FakeRequests([remote_disconnected(), remote_disconnected(), kline_payload()])
        data.requests = fake

        market = data.fetch_market_data(make_params())

        self.assertEqual(fake.calls, 3)
        self.assertEqual(len(market.df), 2)
        self.assertEqual(list(market.df.columns), list(data.BT_COLUMNS))
        # 退避是分钟级、逐次翻倍：1 分钟、2 分钟
        self.assertEqual(self.fake_time.slept, [60, 120])

    def test_backoff_is_minute_scale_and_doubles(self):
        """退避要按分钟走，而且逐次翻倍

        实测"立刻重试"同样有效（失败是每次请求各自独立的，见 utils/data.py 那段注释），
        所以这个等待不是必需的，是刻意留的余量 —— 坏掉的比例本身以分钟为单位在变。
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
        fake = FakeRequests([remote_disconnected()])
        data.requests = fake

        with self.assertRaises(requests.exceptions.ConnectionError):
            data.fetch_market_data(make_params())

        self.assertEqual(fake.calls, data.FETCH_ATTEMPTS)
        self.assertEqual(len(self.fake_time.slept), data.FETCH_ATTEMPTS - 1)

    def test_page_path_does_not_retry(self):
        """网页侧 attempts=1：一次不成就抛，不睡不退避

        重试是给没人守着的定时任务用的。页面上用户就在跟前，与其让他盯 7 分钟
        转圈，不如让他自己再点一下。
        """
        fake = FakeRequests([remote_disconnected()])
        data.requests = fake

        with self.assertRaises(requests.exceptions.ConnectionError):
            data.fetch_market_data(make_params(), attempts=data.PAGE_ATTEMPTS)

        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_page_attempts_is_one(self):
        """网页那个常量本身就是"不重试"，别被改成 2 以上"""
        self.assertEqual(data.PAGE_ATTEMPTS, 1)

    def test_bad_json_is_retried(self):
        """错误页不是 JSON，会一路走到 r.json()"""
        fake = FakeRequests([FakeResponse(json.JSONDecodeError("Expecting value", "<html>", 0)), kline_payload()])
        data.requests = fake

        self.assertEqual(len(data.fetch_market_data(make_params()).df), 2)
        self.assertEqual(fake.calls, 2)

    def test_changed_field_count_is_not_retried(self):
        """接口字段数变了，重试几次只是把同一个错误拖慢几倍

        少了字段的话行长和 KLINE_ALL_FIELDS 对不上，构造 DataFrame 就会抛 ValueError ——
        这里刻意不兼容这种响应（见 data._to_market_data）。
        """
        broken = FakeResponse({"rc": 0, "data": {"code": "000001", "name": "平安银行", "klines": ["1,2,3"]}})
        fake = FakeRequests([broken])
        data.requests = fake

        with self.assertRaises(ValueError):
            data.fetch_market_data(make_params())

        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_no_data_means_no_data_not_an_error(self):
        """接口说这个代码没行情（data 是 null）= 结论，不该重试也不该抛"""
        fake = FakeRequests([no_data_payload()])
        data.requests = fake

        market = data.fetch_market_data(make_params())

        self.assertTrue(market.df.empty)
        self.assertEqual(market.name, "")
        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_timeout_is_forwarded(self):
        """超时必须真的传给 requests

        requests 收到 timeout=None 会一直等下去 —— 一次卡住的连接就能把
        APScheduler 的工作线程永久钉住。
        """
        fake = FakeRequests([kline_payload()])
        data.requests = fake

        data.fetch_market_data(make_params())

        self.assertEqual(fake.timeout, make_params().timeout)
        self.assertIsNotNone(fake.timeout)

    def test_kline_row_is_split_by_field_name(self):
        """逗号拼的一行要按字段名拆开，顺序抄错必须当场露馅

        接口返回的是 `日期,开盘,收盘,最高,最低,成交量,成交额,振幅,...` —— **收盘排在
        最高/最低前面**，跟"开高低收"的直觉相反。顺序抄错不会报错，只会安静地画出
        一条最高价低于最低价的 K 线，所以这里连字段内容和它们之间的常识关系一起断言。
        """
        fake = FakeRequests([kline_payload()])
        data.requests = fake

        first = data.fetch_market_data(make_params()).df.iloc[0]

        self.assertEqual(first["开盘"], 10.0)
        self.assertEqual(first["收盘"], 10.5)
        self.assertEqual(first["最高"], 10.6)
        self.assertEqual(first["最低"], 9.9)
        self.assertEqual(first["成交量"], 1000)
        # 行情的底线：最高价不低于其它三个价，最低价不高于其它三个价
        self.assertGreaterEqual(first["最高"], max(first["开盘"], first["收盘"], first["最低"]))
        self.assertLessEqual(first["最低"], min(first["开盘"], first["收盘"], first["最高"]))

    def test_name_rides_along_without_extra_request(self):
        """标的名和 K 线在同一个响应里，捎上它不该多打一次接口

        页面把 name 显示在 K 线图上方，一次点击仍然只发一个请求。
        """
        fake = FakeRequests([kline_payload(name="中证红利ETF招商")])
        data.requests = fake

        market = data.fetch_market_data(make_params("515080"))

        self.assertEqual(market.name, "中证红利ETF招商")
        self.assertEqual(fake.calls, 1)

    def test_backtrader_df_has_datetime_index(self):
        """取数之后的规范化仍要产出英文列名 + DatetimeIndex"""
        fake = FakeRequests([kline_payload()])
        data.requests = fake

        df = data.to_backtrader_df(data.fetch_market_data(make_params()).df)

        self.assertEqual(list(df.columns), ["date", "open", "close", "high", "low", "volume"])
        self.assertIsInstance(df.index, pd.DatetimeIndex)


class SecidTest(unittest.TestCase):
    """代码 -> secid 的市场号，以及"一次请求"这条底线"""

    def setUp(self):
        self._original_requests = data.requests
        self._original_time = data.time
        data.time = FakeTime()

    def tearDown(self):
        data.requests = self._original_requests
        data.time = self._original_time

    def fetch(self, symbol: str):
        fake = FakeRequests([kline_payload()])
        data.requests = fake
        return fake, data.fetch_market_data(make_params(symbol))

    def test_market_number_by_prefix(self):
        """6/5/9 开头是沪市(1)，0/2/3/4/8 开头是深市(0)

        这十种品种是逐个实测过接口的，落错一个就会出现"这只票没数据"。
        深市 ETF（15xxxx）和北交所（4/8xxxx）容易顺手写成 1，特意列进来。
        """
        for symbol, expected in [
            ("600519", "1.600519"),  # 沪主板
            ("688981", "1.688981"),  # 科创板
            ("515080", "1.515080"),  # 沪市 ETF
            ("510300", "1.510300"),  # 沪市 ETF
            ("900901", "1.900901"),  # 沪市 B 股
            ("000001", "0.000001"),  # 深主板
            ("300750", "0.300750"),  # 创业板
            ("159915", "0.159915"),  # 深市 ETF
            ("200011", "0.200011"),  # 深市 B 股
            ("430047", "0.430047"),  # 北交所
        ]:
            with self.subTest(symbol=symbol):
                fake, _ = self.fetch(symbol)
                self.assertEqual(fake.params["secid"], expected)

    def test_etf_makes_exactly_one_request(self):
        """ETF 只发一个请求 —— 这是 515080 能不能查出来的全部差别

        akshare 的 fund_etf_hist_em 会把市场号查准当成前提，为此先拉一份全市场 ETF
        代码表：1619 只、每页 100 条 = 17 个串行请求，而且必须全部成功才轮到 kline。
        单次请求被掐的概率不低，17 次全中的概率约等于 0 —— 所以 515080 在页面上
        从来没查出来过，而只要 1 次请求的 000001 常常能查出来。

        这个用例红了就说明那条分页老路又回来了。
        """
        fake, market = self.fetch("515080")

        self.assertEqual(fake.calls, 1)
        self.assertEqual(len(market.df), 2)

    def test_no_second_request_when_code_has_no_data(self):
        """没数据就直接罢手，不许换个市场号再试

        猜错市场号时拿到的可能是个**别的标的**：secid=1.000001 是上证指数，
        secid=0.000001 才是平安银行，而两者的 code 字段都是 '000001' —— 响应里
        没有任何东西能让我们事后分辨。所以"两个都试一遍"不是兜底，是静静地
        把别人的 K 线端给用户。
        """
        fake = FakeRequests([no_data_payload()])
        data.requests = fake

        market = data.fetch_market_data(make_params("515080"))

        self.assertTrue(market.df.empty)
        self.assertEqual(fake.calls, 1, "又拿另一个市场号试了一次")
        self.assertEqual(fake.params["secid"], "1.515080")

    def test_period_and_adjust_are_mapped(self):
        """daily/qfq 要翻成接口认的数字，翻错了接口不报错、只是给错数据"""
        params = AkshareParams(
            symbol="000001", period="weekly", start_date="20230101", end_date="20251231", adjust="hfq"
        )
        fake = FakeRequests([kline_payload()])
        data.requests = fake

        data.fetch_market_data(params)

        self.assertEqual(fake.params["klt"], "102")
        self.assertEqual(fake.params["fqt"], "2")
        self.assertEqual(fake.params["beg"], "20230101")
        self.assertEqual(fake.params["end"], "20251231")

    def test_date_column_normalized_to_date(self):
        """接口给的是字符串日期，出口统一成 date，下游不必猜"""
        _, market = self.fetch("515080")

        self.assertIsInstance(market.df["日期"].iloc[0], datetime.date)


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
