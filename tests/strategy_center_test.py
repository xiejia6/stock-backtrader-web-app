"""策略管理只用临时库与离线行情，不启动实际任务。"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from monitor import signals, store
from monitor.schemas import JobConfig
from strategy import catalog as lib
from strategy import runtime
from utils.processing import run_backtrader, run_equity_curve
from utils.schemas import StrategyBase

ROOT = Path(__file__).resolve().parents[1]


class CatalogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "test.db"
        db = patch.object(store, "DEFAULT_DB_PATH", self.db)
        db.start()
        self.addCleanup(db.stop)
        self.definition = lib.seeds()["Ma"].model_copy(deep=True)

    def test_migration_pins_existing_jobs_and_does_not_reseed(self):
        with sqlite3.connect(self.db) as conn:
            conn.executescript(store.SCHEMA.replace("strategy_version INTEGER NOT NULL DEFAULT 1,", ""))
            conn.execute(
                """INSERT INTO jobs(name,symbol,period,adjust,strategy,params,cron,notify_mode,
                lookback_days,created_at,updated_at) VALUES ('old','600519','daily','qfq','Ma','{}',
                '5 18 * * 1-5','signal',365,'','')"""
            )
        conn.close()
        self.assertEqual(store.list_jobs()[0].strategy_version, 1)
        self.assertEqual(list(lib.catalog()), ["Ma", "MaCross", "BollRsi"])
        self.definition.title = "第二版"
        with patch.object(runtime, "trial"):
            lib.save("Ma", self.definition, 0, True)
        store._initialized.discard(self.db)
        self.assertEqual(lib.catalog()["Ma"]["live"].title, "第二版")
        self.assertEqual(lib.version_of("Ma", 1).title, "单均线")
        old = store.list_jobs()[0]
        self.assertEqual(old.strategy_version, 1)
        lib.change("Ma", 1, "disable")
        store.save_job(old)
        with self.assertRaises(ValueError):
            store.save_job(JobConfig(name="new", symbol="600519", strategy="Ma", strategy_version=2))
        lib.change("Ma", 2, "rollback", 1)
        row = lib.catalog()["Ma"]
        self.assertEqual(row["version"], 3)
        self.assertFalse(row["enabled"])
        self.assertEqual(row["live"], lib.version_of("Ma", 1))
        lib.change("Ma", 3, "enable")
        old.strategy_version = 3
        store.save_job(old)
        self.assertEqual(store.list_jobs()[0].strategy_version, 3)

    def test_drafts_and_conflicts(self):
        lib.save("Copy", self.definition, None)
        self.assertFalse(lib.catalog()["Copy"]["enabled"])
        with self.assertRaises(ValueError):
            lib.save("Copy", self.definition, None)
        with self.assertRaises(ValueError):
            lib.save("Copy", self.definition, 0)
        lib.change("Copy", 1, "delete")
        self.assertNotIn("Copy", lib.catalog())
        with self.assertRaises(ValueError):
            lib.change("Ma", 0, "delete")
        lib.save("Ma", self.definition, 0)
        lib.change("Ma", 1, "discard")
        self.assertIsNone(lib.catalog()["Ma"]["draft"])
        self.assertEqual(lib.catalog()["Ma"]["version"], 1)

    def test_parameter_bounds(self):
        for changes in [dict(max=10), dict(step=0), dict(max=10000), dict(label="")]:
            definition = self.definition.model_copy(deep=True)
            definition.params[0].update(changes)
            with self.assertRaises(ValueError):
                definition.validate_grid()

    def test_management_disabled_by_default(self):
        with patch.dict("os.environ", STRATEGY_ADMIN_TOKEN=""):
            page = AppTest.from_file(str(ROOT / "pages/2_策略管理.py")).run()
            self.assertFalse(page.exception)
            self.assertFalse(page.button)
            self.assertFalse(page.text_input)
            self.assertFalse(self.db.exists())

    def test_disabled_strategies_hidden_but_pinned_tasks_still_run(self):
        for code in lib.seeds():
            lib.change(code, 0, "disable")
        self.assertEqual(lib.active(), {})
        frame, _ = runtime.sample()
        self.assertEqual(signals.detect_signal(frame, "Ma", {"maperiod": 15}, 1).bars, len(frame))

    def test_admin_page(self):
        with patch.dict("os.environ", STRATEGY_ADMIN_TOKEN="local-test-only"):
            page = AppTest.from_file(str(ROOT / "pages/2_策略管理.py"), default_timeout=20).run()
            self.assertFalse(page.exception)
            self.assertEqual(len(page.button), 1)
            page.text_input[0].set_value("wrong")
            page.button[0].click().run()
            self.assertTrue(page.error)
            page.text_input[0].set_value("local-test-only")
            page.button[0].click().run()
            self.assertFalse(page.exception)
            page.button(key="copy_Ma").click().run()
            self.assertFalse(page.exception)
            self.assertEqual(next(x.value for x in page.text_input if x.label == "策略名称"), "单均线 副本")

    def test_monitor_page_keeps_old_version_until_explicit_switch(self):
        job_id = store.save_job(JobConfig(name="old", symbol="600519", strategy="Ma", params={"maperiod": 17}))
        self.definition.title = "新版"
        with patch.object(runtime, "trial"):
            lib.save("Ma", self.definition, 0, True)
        with patch("monitor.scheduler.get_scheduler"), patch(
            "monitor.scheduler.next_run_time", return_value=None
        ), patch("monitor.scheduler.sync_jobs"):
            page = AppTest.from_file(str(ROOT / "pages/1_Monitor.py"), default_timeout=10).run()
            self.assertFalse(page.exception)
            page.button(key="btn_edit").click().run()
            choice = next(x for x in page.selectbox if x.label == "策略")
            self.assertEqual(choice.value, ("Ma", 1))
            self.assertEqual(next(x.value for x in page.number_input if x.label == "均线周期"), 17)
            choice.select(("Ma", 2)).run()
            self.assertEqual(next(x.value for x in page.number_input if x.label == "均线周期"), 15)
            next(b for b in page.button if b.label == "保存修改").click().run()
            self.assertFalse(page.exception)
            self.assertEqual(store.get_job(job_id).strategy_version, 2)

    def test_backtest_page_uses_published_version(self):
        from tests.processing_test import fake_market

        self.definition.title = "自定义"
        self.definition.params[0].update(label="测试周期", min=15, max=17)
        with patch.object(runtime, "trial"):
            lib.save("Demo", self.definition, None, True)
        with patch("monitor.scheduler.start_scheduler"), patch("utils.processing.gen_market_data", fake_market):
            page = AppTest.from_file(str(ROOT / "backtrader_app.py"), default_timeout=25).run()
            self.assertFalse(page.exception)
            next(x for x in page.selectbox if x.label == "策略").select(("Demo", 1)).run()
            next(b for b in page.button if b.label == "开始回测").click().run()
            self.assertFalse(page.exception)
            self.assertEqual([w.value for w in page.warning], [])
            self.assertEqual(page.dataframe[0].value["测试周期"].tolist(), [15, 16])
            self.assertEqual(len(page.metric), 7)
            with patch.object(runtime, "trial"):
                lib.save("Demo", self.definition, 1, True)
            page.run()
            self.assertFalse(page.exception)
            self.assertFalse(page.metric)

    def test_publish_and_versioned_execution(self):
        self.definition.source = """class Strategy(BaseStrategy):
    params = (("maperiod",15),)
    def next(self):
        if not self.position and self.data.open[0]>0:
            self.buy()
"""
        lib.save("Demo", self.definition, None, True)
        job_id = store.save_job(JobConfig(name="job", symbol="600519", strategy="Demo"))
        frame, settings = runtime.sample()
        old = runtime.model_for("Demo", 1, self.definition.defaults)
        first = run_equity_curve(frame, old, settings)
        self.assertEqual(len(first.trades), 1)
        self.definition.source = self.definition.source.replace("self.buy()", "pass")
        lib.save("Demo", self.definition, 1, True)
        new = runtime.model_for("Demo", 2, self.definition.defaults)
        self.assertTrue(run_equity_curve(frame, new, settings).trades.empty)
        job = store.get_job(job_id)
        self.assertEqual(len(signals.detect_signal(frame, job.strategy, job.params, job.strategy_version).trades), 1)
        self.definition.source = "class Strategy("
        with self.assertRaisesRegex(ValueError, "语法"):
            lib.save("Demo", self.definition, 2, True)
        self.assertEqual(lib.catalog()["Demo"]["version"], 2)


class WorkerTests(unittest.TestCase):
    def test_migrated_scripts_match_builtin_engines(self):
        frame, settings = runtime.sample()
        for code, definition in lib.seeds().items():
            with self.subTest(code=code):
                original = StrategyBase(name=code, params=definition.defaults)
                script = StrategyBase(name="Copy", source=definition.source, params=definition.defaults)
                for model in (original, script):
                    model.params = {k: range(v, v + 1) for k, v in definition.defaults.items()}
                pd.testing.assert_frame_equal(
                    run_backtrader(frame, original, settings), run_backtrader(frame, script, settings)
                )
                original.params = script.params = definition.defaults
                expected = run_equity_curve(frame, original, settings)
                actual = run_equity_curve(frame, script, settings)
                self.assertEqual(expected.stats, actual.stats)
                self.assertEqual(expected.overlays, actual.overlays)
                pd.testing.assert_frame_equal(expected.curve, actual.curve)
                pd.testing.assert_frame_equal(expected.trades, actual.trades)
                self.assertEqual(runtime.run("signal", frame, original), runtime.run("signal", frame, script))

    def test_no_parameters_and_price_fields(self):
        source = """class Strategy(BaseStrategy):
    def next(self):
        if self.data.open[0] > 0 and not self.position:
            self.buy()
"""
        result = runtime.trial(lib.Definition(title="固定", source=source, params=[]))
        self.assertEqual(len(result["trades"]["data"]), 1)

    def test_invalid_scripts(self):
        for line in ("import os", "open('file')", "self.__class__"):
            with self.assertRaises(ValueError):
                runtime.request("check", "class Strategy(BaseStrategy):\n    def next(self):\n        " + line)
        with patch.object(runtime, "TIMEOUT", 0.1), self.assertRaisesRegex(ValueError, "终止"):
            runtime.request("check", "while True: pass")
