"""定时监控模块测试

刻意用合成行情：这几个用例要断言的是状态机行为（买卖必须交替、最后一根 bar
才决定信号），真实行情做不到确定性，而 tests/base_test.py 那套已经覆盖了真实数据。
"""

import os
import smtplib
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
from pydantic import ValidationError

from monitor import notify, runner, signals, store
from monitor.schemas import JobConfig, Overlay, RunRecord, SmtpConfig
from utils.data import FETCH_ATTEMPTS, BaostockError

# 取数失败的替身。真跑起来网络出问题时抛的就是这个（baostock 的失败不抛异常、
# 只给一个非 0 的 error_code，utils.data 把它转成 BaostockError），异常类名会
# 原样写进预警邮件的主题和正文，下面的断言断的正是这一点。
FETCH_FAILURE = BaostockError("10002007 网络接收错误。")


def make_stock_df(closes: list) -> pd.DataFrame:
    """按收盘价序列造一份规范化行情（英文列名 + DatetimeIndex）"""
    n = len(closes)
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=n, freq="D").strftime("%Y-%m-%d"),
            "open": closes,
            "close": closes,
            "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes],
            "volume": np.full(n, 1000.0),
        }
    )
    frame.index = pd.to_datetime(frame["date"])
    return frame


class SignalTest(unittest.TestCase):
    """detect_signal 的状态机行为"""

    def test_buy_on_last_bar(self):
        """最后一根 bar 首次上穿均线 -> 报买入信号

        前 59 根横在 10 元，此时 MA15 恰好等于收盘价，"close > sma" 不成立；
        最后一根拉到 20，是第一次真正上穿，所以买入信号必须落在最后一根 bar 上。

        这条同时是"最后一根 bar 的委托通知要补发"的回归测试：backtrader 在下一根
        bar 开头才派发通知，不补发就永远读不到最新一根 bar 的动作。
        """
        result = signals.detect_signal(make_stock_df([10.0] * 59 + [20.0]), "Ma", {"maperiod": 15})

        self.assertEqual(result.signal, "BUY")
        self.assertEqual(result.bar_date, "2024-02-29")
        self.assertEqual(result.price, 20.0)
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.overlays[0].label, "MA15")

    def test_no_signal_when_flat(self):
        """一路横盘没有穿越 -> 无操作"""
        result = signals.detect_signal(make_stock_df([10.0] * 60), "Ma", {"maperiod": 15})

        self.assertEqual(result.signal, "NONE")
        self.assertEqual(result.trades, [])
        self.assertEqual(result.position, 0)
        # 横盘时 MA15 与收盘价相等，指标快照仍应取到
        self.assertEqual(result.context, {"MA15": 10.0})

    def test_trades_alternate(self):
        """先涨后跌 -> 买卖严格交替

        这是去重逻辑的前提：持仓期间策略不会再发买入，只有状态翻转才产生新动作。
        一旦下单被 broker 拒掉（例如本金不够），持仓会永远停在 0，这里就会退化成
        连续买入。
        """
        closes = list(np.linspace(10, 20, 40)) + list(np.linspace(20, 12, 20))
        result = signals.detect_signal(make_stock_df(closes), "Ma", {"maperiod": 15})

        actions = [t.action for t in result.trades]
        # 上穿一次、下穿一次，各自被记录
        self.assertEqual(actions, ["BUY", "SELL"])
        # 最后一根 bar 在下跌途中且已空仓，不该再有动作
        self.assertEqual(result.signal, "NONE")

    def test_macross_overlays(self):
        """MaCross 应带上快慢两条均线"""
        result = signals.detect_signal(make_stock_df([10.0] * 60), "MaCross", {"fast_length": 5, "slow_length": 20})

        self.assertEqual([(o.label, o.period) for o in result.overlays], [("MA fast", 5), ("MA slow", 20)])

    def test_unknown_strategy(self):
        """未知策略名应显式报错，而不是静默返回无信号"""
        with self.assertRaises(KeyError):
            signals.detect_signal(make_stock_df([10.0] * 60), "NoSuchStrategy", {})

    def test_boll_rsi_overlays_are_a_series(self):
        """BollRsi 的周布林带走 values 那条路，日线的 rolling(N).mean() 表达不了它

        200 根日线约 28 周，够 bb_period=20 的带子攒出来了。
        """
        params = {"bb_period": 20, "bb_devfactor": 2, "rsi_period": 14, "rsi_threshold": 30}
        result = signals.detect_signal(make_stock_df([10.0] * 200), "BollRsi", params)

        self.assertEqual([o.label for o in result.overlays], ["BB mid", "BB low"])
        for overlay in result.overlays:
            self.assertIsNone(overlay.period)
            self.assertEqual(overlay.values[result.bar_date], 10.0, "横盘行情里中轨和上下轨都该落在 10 元")


class OverlayTest(unittest.TestCase):
    """叠加线：period（日线均线）与 values（策略自算的序列）恰给其一

    两个字段是"或"的关系，谁也没给是**静默**出错的地方：图表层会在 pandas 里
    rolling(None) 炸掉，报错指不回这里。配置文件反序列化不受影响 —— Overlay 只在一个
    信号结果的构造点出现，从不落库（store.py 存的是 JobConfig / RunRecord / SmtpConfig）。
    """

    def test_both_sources_is_an_error(self):
        with self.assertRaises(ValidationError):
            Overlay(label="x", period=20, values={"2024-01-01": 1.0})

    def test_no_source_is_an_error(self):
        with self.assertRaises(ValidationError):
            Overlay(label="x")

    def test_either_source_alone_is_fine(self):
        self.assertEqual(Overlay(label="x", period=20).period, 20)
        self.assertEqual(Overlay(label="x", values={"2024-01-01": 1.0}).values, {"2024-01-01": 1.0})


class StoreTest(unittest.TestCase):
    """任务配置与信号台账的持久化"""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._original = store.DEFAULT_DB_PATH
        store.DEFAULT_DB_PATH = Path(self._tmpdir.name) / "monitor.db"
        store._initialized.clear()
        store.init_db()

    def tearDown(self):
        store.DEFAULT_DB_PATH = self._original
        store._initialized.clear()
        self._tmpdir.cleanup()

    def make_job(self, name: str = "job") -> JobConfig:
        return JobConfig(name=name, symbol="600519", strategy="Ma", params={"maperiod": 15})

    def test_crud_roundtrip(self):
        """存进去再读出来，字段要一致"""
        job_id = store.save_job(self.make_job())
        loaded = store.get_job(job_id)

        self.assertEqual(loaded.name, "job")
        self.assertEqual(loaded.params, {"maperiod": 15})
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.notify_mode, "signal")

    def test_duplicate_name_rejected(self):
        """任务名唯一，重名要报错而不是静默覆盖"""
        store.save_job(self.make_job("a"))
        with self.assertRaises(ValueError):
            store.save_job(self.make_job("a"))

    def test_delete_cascades(self):
        """删任务要连带清掉执行记录和信号台账"""
        job_id = store.save_job(self.make_job())
        store.mark_signal_sent(job_id, "BUY", "2024-01-01", 10.0)
        store.delete_job(job_id)

        self.assertEqual(store.list_jobs(), [])
        self.assertFalse(store.signal_sent(job_id, "BUY", "2024-01-01"))

    def test_signal_ledger_dedupes(self):
        """同一个 (任务, 信号, 信号日) 只登记一次"""
        job_id = store.save_job(self.make_job())
        self.assertFalse(store.signal_sent(job_id, "BUY", "2024-01-01"))

        store.mark_signal_sent(job_id, "BUY", "2024-01-01", 10.0)
        store.mark_signal_sent(job_id, "BUY", "2024-01-01", 99.0)

        self.assertTrue(store.signal_sent(job_id, "BUY", "2024-01-01"))
        # 不同信号日不受影响
        self.assertFalse(store.signal_sent(job_id, "BUY", "2024-01-02"))
        self.assertEqual(len(store.recent_signals(job_id)), 1)

    def test_smtp_roundtrip(self):
        """SMTP 配置读写"""
        store.save_smtp(SmtpConfig(host="smtp.test", port=465, username="u@test.com", recipients=["a@test.com"]))

        loaded = store.load_smtp()
        self.assertEqual(loaded.host, "smtp.test")
        self.assertEqual(loaded.recipients, ["a@test.com"])
        self.assertTrue(loaded.is_ready)

    def test_smtp_not_ready_without_recipients(self):
        """缺收件人时不算配置完整，避免静默发出无收件人的信"""
        self.assertFalse(SmtpConfig(host="smtp.test", username="u@test.com").is_ready)
        self.assertFalse(SmtpConfig(host="smtp.test", recipients=["a@test.com"]).is_ready)


class FreshDatabaseTest(unittest.TestCase):
    """库文件还不存在、又没调过 init_db() 时也必须能用

    `streamlit run backtrader_app.py` 和 serve.py 都是先经调度器的 sync_jobs()
    读任务表的，那条路上没人调 init_db()（它只在 pages/1_Monitor.py 里，而那个
    页面比主页面后加载）。正确性一旦依赖调用顺序，全新部署就是起不来。
    """

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._original = store.DEFAULT_DB_PATH
        self.db = Path(self._tmpdir.name) / "never_created.db"
        store.DEFAULT_DB_PATH = self.db
        store._initialized.clear()

    def tearDown(self):
        store.DEFAULT_DB_PATH = self._original
        store._initialized.clear()
        self._tmpdir.cleanup()

    def test_read_without_init(self):
        """直接读不能抛，库文件要顺手建出来"""
        self.assertFalse(self.db.exists())

        self.assertEqual(store.list_jobs(), [])
        self.assertEqual(store.list_runs(), [])
        self.assertEqual(store.load_smtp().host, "")

        self.assertTrue(self.db.exists())

    def test_write_without_init(self):
        """直接写也一样"""
        job_id = store.save_job(JobConfig(name="job", symbol="600519", strategy="Ma", params={"maperiod": 15}))

        self.assertEqual([j.name for j in store.list_jobs()], ["job"])
        self.assertIsNotNone(store.get_job(job_id))


class NotifyTest(unittest.TestCase):
    """邮件组装"""

    def setUp(self):
        self.sent = {}
        self._original_ssl = smtplib.SMTP_SSL
        self._original_smtp = smtplib.SMTP
        test_case = self

        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                test_case.sent["endpoint"] = (host, port)

            def starttls(self):
                test_case.sent["starttls"] = True

            def login(self, username, password):
                test_case.sent["login"] = (username, password)

            def send_message(self, msg):
                test_case.sent["msg"] = msg

            def quit(self):
                pass

            def close(self):
                pass

        smtplib.SMTP_SSL = FakeSMTP
        smtplib.SMTP = FakeSMTP
        self.smtp = SmtpConfig(
            host="smtp.test",
            port=465,
            use_ssl=True,
            username="u@test.com",
            password="secret",
            recipients=["a@test.com"],
        )

    def tearDown(self):
        smtplib.SMTP_SSL = self._original_ssl
        smtplib.SMTP = self._original_smtp

    def test_inline_image_is_related_to_html(self):
        """内嵌图片必须和 HTML 同处一个 multipart/related，否则邮件里显示不出来"""
        notify.send_mail(self.smtp, subject="hi", html_body='<img src="cid:signal-chart.png"/>', image=b"png")

        msg = self.sent["msg"]
        # 顶层是 alternative：text/plain 兜底 + (text/html + image/png)
        self.assertEqual(msg.get_content_type(), "multipart/alternative")
        plain_part, body_part = msg.get_payload()

        self.assertEqual(plain_part.get_content_type(), "text/plain")
        self.assertEqual(body_part.get_content_type(), "multipart/related")

        html_part, image_part = body_part.get_payload()
        self.assertEqual(html_part.get_content_type(), "text/html")
        self.assertEqual(image_part.get_content_type(), "image/png")
        # HTML 里用 cid: 引，图片的 Content-ID 必须对得上
        self.assertEqual(image_part.get("Content-ID"), "<signal-chart.png>")
        self.assertIn(b"cid:signal-chart.png", html_part.get_payload(decode=True))

    def test_ssl_and_starttls_paths(self):
        """SSL 与 STARTTLS 两种连接方式"""
        notify.send_mail(self.smtp, subject="hi", html_body="<p>x</p>")
        self.assertEqual(self.sent["endpoint"], ("smtp.test", 465))
        self.assertNotIn("starttls", self.sent)
        self.assertEqual(self.sent["login"], ("u@test.com", "secret"))

        self.sent.clear()
        plain = SmtpConfig(
            host="smtp.test", port=587, use_ssl=False, username="u@test.com", password="pw", recipients=["a@test.com"]
        )
        notify.send_mail(plain, subject="hi", html_body="<p>x</p>")
        self.assertEqual(self.sent["endpoint"], ("smtp.test", 587))
        self.assertTrue(self.sent["starttls"])

    def test_password_from_env_overrides_stored(self):
        """环境变量 SMTP_PASSWORD 优先，容器里用 env 注入就不必落库"""
        os.environ["SMTP_PASSWORD"] = "from-env"
        try:
            self.assertEqual(notify.resolve_password(self.smtp), "from-env")
        finally:
            del os.environ["SMTP_PASSWORD"]
        self.assertEqual(notify.resolve_password(self.smtp), "secret")

    def test_no_image_means_no_related_part(self):
        """不带图时不应留下空的 related 容器"""
        notify.send_mail(self.smtp, subject="hi", html_body="<p>x</p>")

        self.assertFalse(any(p.get_content_type() == "image/png" for p in self.sent["msg"].walk()))

    def test_subject_carries_signal(self):
        """主题要能一眼看出是哪只票、什么信号"""
        job = JobConfig(name="j", symbol="600519", strategy="Ma", params={"maperiod": 15})
        result = signals.detect_signal(make_stock_df([10.0] * 59 + [20.0]), "Ma", {"maperiod": 15})

        subject = notify.build_subject(job, result)
        self.assertIn("600519", subject)
        self.assertIn("买入信号", subject)
        # 图表标题必须是纯英文：绘图环境没有中文字体
        self.assertNotIn("买", notify.build_chart_title(job, result))


class FailureAlertTest(unittest.TestCase):
    """任务失败时的预警邮件

    只把 judge() 换成抛异常，其余（判重、落库、发信）全部走真实代码 ——
    这三件事正是最容易写错的地方。
    """

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._original_db = store.DEFAULT_DB_PATH
        store.DEFAULT_DB_PATH = Path(self._tmpdir.name) / "alert.db"
        store._initialized.clear()

        # 默认收件人和任务自己的收件人故意不一样：预警必须发给默认那份
        store.save_smtp(
            SmtpConfig(
                host="smtp.test",
                port=465,
                use_ssl=True,
                username="u@test.com",
                password="pw",
                recipients=["default@test.com"],
            )
        )

        self.sent = []
        self.fail_send = False
        self._original_ssl = smtplib.SMTP_SSL
        test_case = self

        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                pass

            def login(self, username, password):
                pass

            def send_message(self, msg):
                if test_case.fail_send:
                    raise smtplib.SMTPException("smtp down")
                test_case.sent.append(msg)

            def quit(self):
                pass

            def close(self):
                pass

        smtplib.SMTP_SSL = FakeSMTP

        self._original_judge = runner.judge
        self.job_id = store.save_job(
            JobConfig(
                name="job",
                symbol="600519",
                strategy="Ma",
                params={"maperiod": 15},
                recipients=["owner@test.com"],
            )
        )

    def tearDown(self):
        runner.judge = self._original_judge
        smtplib.SMTP_SSL = self._original_ssl
        store.DEFAULT_DB_PATH = self._original_db
        store._initialized.clear()
        self._tmpdir.cleanup()

    def fail_with(self, error: Exception) -> RunRecord:
        """让这次执行在取数阶段抛指定的异常"""

        def boom(job):
            raise error

        runner.judge = boom
        return runner.execute_job(self.job_id)

    def succeed(self) -> RunRecord:
        """跑一次成功的执行：横盘 -> 无信号 -> 不发信，用来验证"恢复"能否重置判重"""
        frame = make_stock_df([10.0] * 60)
        runner.judge = lambda job: (frame, signals.detect_signal(frame, "Ma", {"maperiod": 15}))
        return runner.execute_job(self.job_id)

    def body_of(self, index: int = 0) -> str:
        """预警邮件是 text/plain + text/html 两段，取 HTML 那段"""
        msg = self.sent[index]
        html_part = next(p for p in msg.walk() if p.get_content_type() == "text/html")
        return html_part.get_payload(decode=True).decode()

    def test_retryable_failure_alerts_default_recipients(self):
        """连接类失败要发预警，且发给默认收件人而不是任务自己的收件人"""
        record = self.fail_with(FETCH_FAILURE)

        self.assertEqual(record.status, "error")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["To"], "default@test.com")
        self.assertIn("BaostockError", self.sent[0]["Subject"])
        self.assertIn("已发预警", record.message)

    def test_retryable_failure_says_it_retried(self):
        """邮件要写明重试过几次、退避多久 —— 否则会以为程序压根没重试"""
        self.fail_with(FETCH_FAILURE)

        body = self.body_of()
        self.assertIn(f"已尝试 {FETCH_ATTEMPTS} 次", body)
        self.assertIn(notify.RETRY_SCHEDULE, body)
        self.assertIn("取数并判定信号", body)

    def test_unexpected_error_says_not_retried(self):
        """KeyError 这类不在重试名单里，邮件要说清楚重试也不会好转"""
        self.fail_with(KeyError("日期"))

        body = self.body_of()
        self.assertIn("未做重试", body)
        self.assertNotIn("已尝试", body)

    def test_same_error_alerts_once(self):
        """接口整段时间不通时每个 tick 都失败，同一种异常只发第一封"""
        self.fail_with(FETCH_FAILURE)
        second = self.fail_with(FETCH_FAILURE)

        self.assertEqual(len(self.sent), 1)
        self.assertIn("未重复发预警", second.message)
        # 异常本身仍要如实记进执行记录，只是不再发信
        self.assertIn("BaostockError", second.message)

    def test_different_error_alerts_again(self):
        """错误类型变了要重新提醒 —— 这是另一个问题，不是一个问题的重复"""
        self.fail_with(FETCH_FAILURE)
        self.fail_with(KeyError("日期"))

        self.assertEqual(len(self.sent), 2)

    def test_recovery_resets_the_dedupe(self):
        """中间成功过一次，之后再失败就要重新发"""
        self.fail_with(FETCH_FAILURE)
        self.assertEqual(self.succeed().status, "ok")
        self.fail_with(FETCH_FAILURE)

        self.assertEqual(len(self.sent), 2)

    def test_no_default_recipients_is_recorded_not_raised(self):
        """没配默认收件人就发不出去，但只能记账，不能把异常抛给调度器"""
        store.save_smtp(SmtpConfig(host="smtp.test", username="u@test.com"))

        record = self.fail_with(FETCH_FAILURE)

        self.assertEqual(self.sent, [])
        self.assertIn("未发预警", record.message)

    def test_alert_failure_does_not_escape(self):
        """预警自己也发不出去时只能记账 —— 异常冲出去会中断整个调度"""
        self.fail_send = True

        record = self.fail_with(FETCH_FAILURE)

        self.assertEqual(record.status, "error")
        self.assertIn("预警未发出", record.message)


if __name__ == "__main__":
    unittest.main()
