"""验证用户能看到的指南、复制的完整代码和脚本执行器一致。"""

import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from frames.strategy_examples import CROSS, FIXED, TEMPLATE
from strategy.catalog import Definition
from strategy.runtime import model_for, request, run, sample
from strategy.script_api import script_namespace

GUIDE = Path(__file__).resolve().parents[1] / "pages/3_策略编制指南.py"


class GuideTest(unittest.TestCase):
    def test_public_reference_matches_worker(self):
        with patch.dict("os.environ", STRATEGY_ADMIN_TOKEN=""), patch(
            "monitor.store.connect", side_effect=AssertionError
        ):
            page = AppTest.from_file(str(GUIDE), default_timeout=10).run()
            self.assertFalse(page.exception)
            self.assertEqual(len(page.tabs), 6)
            self.assertEqual(
                [block.value.strip() for block in page.code], [source.strip() for source in (TEMPLATE, CROSS, FIXED)]
            )
            self.assertEqual(set(page.selectbox[0].options), set(vars(script_namespace()["bt"].ind)))
            self.assertTrue(any("MovingAverageSimple" in block.value for block in page.markdown))
            page.selectbox[0].select("MACD").run()
            self.assertFalse(page.exception)
            content = " ".join(block.value for block in page.markdown)
            self.assertIn("period_me1=12", content)
            self.assertIn("macd、signal", content)
            self.assertIn("overlay_series(self)", content)

    def test_copyable_strategies(self):
        for source, defaults in [(TEMPLATE, {"period": 15}), (CROSS, {"fast": 5, "slow": 20}), (FIXED, {})]:
            with self.subTest(defaults=defaults):
                self.assertEqual(request("check", source), defaults)
                result = request("trial", source, params=defaults)
                self.assertEqual(len(result["curve"]["data"]), 360)
                self.assertTrue(result["trades"]["data"])

    def test_cross_overlays_and_context(self):
        definition = Definition(title="示例", source=CROSS, params=[])
        strategy = model_for("Guide", 1, {"fast": 5, "slow": 20}, definition)
        frame, config = sample()
        signal = run("signal", frame, strategy)
        equity = run("equity", frame, strategy, config)
        self.assertEqual(set(signal.context), {"快线", "慢线"})
        slow, fast = signal.overlays
        self.assertEqual((slow.label, slow.period), ("Slow MA", 20))
        self.assertEqual(equity.overlays, {"Fast MA": fast.values})
        self.assertEqual(fast.values[signal.bar_date], signal.context["快线"])
