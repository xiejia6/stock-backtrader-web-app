"""行情取数的重试与超时，以及后加的列在老库上的迁移

不联网：把 akshare 和 time.sleep 都换成假的，断言的是"失败后重试几次、
什么时候放弃、哪些错不该重试"，真实行情做不到确定性。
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


class FakeAkshare:
    """按脚本依次返回或抛出的假 akshare

    outcomes 里最后一项会被重复使用，所以 ["报错"] 就是"一直报错"，
    ["报错", "报错", df] 是"错两次再成功"。

    两个接口都实现了：分流逻辑本身也是被测对象，只桩一个就断言不了走的是哪条路。
    """

    def __init__(self, outcomes: list):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.method: str = ""  # 最后调用的接口名
        self.kwargs: dict = {}

    def _respond(self, name: str, kwargs: dict):
        self.calls += 1
        self.method = name
        self.kwargs = kwargs
        outcome = self.outcomes[0] if len(self.outcomes) == 1 else self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def stock_zh_a_hist(self, **kwargs):
        return self._respond("stock_zh_a_hist", kwargs)

    def fund_etf_hist_em(self, **kwargs):
        return self._respond("fund_etf_hist_em", kwargs)


class FakeTime:
    """记下 sleep 了多久，别让测试真的等"""

    def __init__(self):
        self.slept: list = []

    def sleep(self, seconds):
        self.slept.append(seconds)


def make_params(symbol: str = "000001") -> AkshareParams:
    return AkshareParams(symbol=symbol, period="daily", start_date="20230101", end_date="20251231", adjust="qfq")


def make_raw_df() -> pd.DataFrame:
    """akshare 那种中文列名的行情"""
    return pd.DataFrame(
        {
            "日期": ["2024-01-02", "2024-01-03"],
            "开盘": [10.0, 10.5],
            "收盘": [10.5, 10.8],
            "最高": [10.6, 10.9],
            "最低": [9.9, 10.4],
            "成交量": [1000.0, 1200.0],
        }
    )


def remote_disconnected() -> Exception:
    """用户实际遇到的那个异常，逐字构造"""
    return requests.exceptions.ConnectionError(
        "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"
    )


class FetchRetryTest(unittest.TestCase):
    """fetch_stock_df 的重试行为"""

    def setUp(self):
        self._original_ak = data.ak
        self._original_time = data.time
        self.fake_time = FakeTime()
        data.time = self.fake_time

    def tearDown(self):
        data.ak = self._original_ak
        data.time = self._original_time

    def test_retries_then_succeeds(self):
        """连不上要重试，重试成功就不该把异常抛给调用方"""
        fake = FakeAkshare([remote_disconnected(), remote_disconnected(), make_raw_df()])
        data.ak = fake

        df = data.fetch_stock_df(make_params())

        self.assertEqual(fake.calls, 3)
        self.assertEqual(len(df), 2)
        self.assertEqual(list(df.columns), list(data.BT_COLUMNS))
        # 退避是分钟级、逐次翻倍：1 分钟、2 分钟
        self.assertEqual(self.fake_time.slept, [60, 120])

    def test_backoff_is_minute_scale_and_doubles(self):
        """退避要按分钟走，而且逐次翻倍

        接口的限流是分钟级的，秒级退避（曾经是 1.5s / 3s）等于没退避：几次尝试在
        5 秒内打完，而重试这个动作本身也在给限流添柴，只会让它更早把 IP 掐死。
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
        fake = FakeAkshare([remote_disconnected()])
        data.ak = fake

        with self.assertRaises(requests.exceptions.ConnectionError):
            data.fetch_stock_df(make_params())

        self.assertEqual(fake.calls, data.FETCH_ATTEMPTS)
        self.assertEqual(len(self.fake_time.slept), data.FETCH_ATTEMPTS - 1)

    def test_page_path_does_not_retry(self):
        """网页侧 attempts=1：一次不成就抛，不睡不退避

        重试是给没人守着的定时任务用的。页面上用户就在跟前，与其让他盯 7 分钟
        转圈，不如让他自己再点一下。
        """
        fake = FakeAkshare([remote_disconnected()])
        data.ak = fake

        with self.assertRaises(requests.exceptions.ConnectionError):
            data.fetch_stock_df(make_params(), attempts=data.PAGE_ATTEMPTS)

        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_page_attempts_is_one(self):
        """网页那个常量本身就是"不重试"，别被改成 2 以上"""
        self.assertEqual(data.PAGE_ATTEMPTS, 1)

    def test_bad_json_is_retried(self):
        """akshare 不做 raise_for_status，错误页会一路走到 r.json()"""
        fake = FakeAkshare([json.JSONDecodeError("Expecting value", "<html>", 0), make_raw_df()])
        data.ak = fake

        self.assertEqual(len(data.fetch_stock_df(make_params())), 2)
        self.assertEqual(fake.calls, 2)

    def test_unexpected_error_is_not_retried(self):
        """列名变了之类的错，重试几次只是把同一个错误拖慢几倍"""
        fake = FakeAkshare([KeyError("日期")])
        data.ak = fake

        with self.assertRaises(KeyError):
            data.fetch_stock_df(make_params())

        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_empty_means_no_data_not_an_error(self):
        """接口正常返回空表 = 这个代码没数据，不该重试也不该抛"""
        fake = FakeAkshare([pd.DataFrame()])
        data.ak = fake

        self.assertTrue(data.fetch_stock_df(make_params()).empty)
        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.fake_time.slept, [])

    def test_timeout_is_forwarded(self):
        """超时必须真的传给 requests

        akshare 自己的默认是 None，而 requests 收到 None 会一直等下去 ——
        一次卡住的连接就能把 APScheduler 的工作线程永久钉住。
        """
        fake = FakeAkshare([make_raw_df()])
        data.ak = fake

        data.fetch_stock_df(make_params())

        self.assertEqual(fake.kwargs["timeout"], make_params().timeout)
        self.assertIsNotNone(fake.kwargs["timeout"])

    def test_backtrader_df_has_datetime_index(self):
        """取数之后的规范化仍要产出英文列名 + DatetimeIndex"""
        fake = FakeAkshare([make_raw_df()])
        data.ak = fake

        df = data.to_backtrader_df(data.fetch_stock_df(make_params()))

        self.assertEqual(list(df.columns), ["date", "open", "close", "high", "low", "volume"])
        self.assertIsInstance(df.index, pd.DatetimeIndex)


class FetcherRoutingTest(unittest.TestCase):
    """股票和沪市基金走不同接口"""

    def setUp(self):
        self._original_ak = data.ak
        self._original_time = data.time
        data.time = FakeTime()

    def tearDown(self):
        data.ak = self._original_ak
        data.time = self._original_time

    def fetch(self, symbol: str):
        fake = FakeAkshare([make_raw_df()])
        data.ak = fake
        return fake, data.fetch_stock_df(make_params(symbol))

    def test_shanghai_fund_uses_fund_endpoint(self):
        """515080 这类沪市 ETF 必须走 fund_etf_hist_em

        走 stock_zh_a_hist 的话市场号按 `startswith("6")` 算成深市，
        secid 拼出 0.515080（不存在），接口正常返回但 klines 为空 ——
        表现就是"这只 ETF 没数据"。
        """
        fake, df = self.fetch("515080")

        self.assertEqual(fake.method, "fund_etf_hist_em")
        self.assertEqual(len(df), 2)

    def test_fund_endpoint_gets_no_timeout(self):
        """fund_etf_hist_em 没有 timeout 形参，多传一个直接 TypeError

        它的超时是源码里写死的 15 秒，不需要外部传。
        """
        fake, _ = self.fetch("515080")

        self.assertNotIn("timeout", fake.kwargs)
        self.assertEqual(fake.kwargs["symbol"], "515080")

    def test_stock_still_uses_stock_endpoint_with_timeout(self):
        """股票那条路不能被这次改动带偏"""
        fake, _ = self.fetch("600519")

        self.assertEqual(fake.method, "stock_zh_a_hist")
        self.assertEqual(fake.kwargs["timeout"], 10.0)

    def test_shenzhen_fund_stays_on_stock_endpoint(self):
        """深市基金（15xxxx）在 stock 接口上市场号本来就对，不该被顺手套走"""
        fake, _ = self.fetch("159915")

        self.assertEqual(fake.method, "stock_zh_a_hist")

    def test_date_column_normalized_to_date(self):
        """两个接口的日期类型不同，出口统一成 date，下游不必猜是哪条路"""
        _, df = self.fetch("515080")

        self.assertIsInstance(df["日期"].iloc[0], datetime.date)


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
