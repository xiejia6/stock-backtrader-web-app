"""侧边栏填的是「万分之几」，喂给 backtrader 的必须是比例

不联网：这一层只做单位换算，但差一个数量级是看不出来的 —— 万3 写成 0.003
（千三）回测照样跑完、收益率看上去也合理，就是每笔都多收了十倍佣金。
"""

import pathlib
import unittest

from streamlit.testing.v1 import AppTest

from frames.sidebar import (
    COMMISSION_IN_TEN_THOUSAND,
    DEFAULT_CASH,
    DEFAULT_COMMISSION,
    DEFAULT_STAKE,
    commission_fee_of,
)

# 侧边栏是 Streamlit 的控件，不跑一遍脚本就拿不到它吐出来的参数。AppTest 在内存里
# 起一个真的脚本运行器，是唯一能把「开关关掉后佣金到底传了几」问出来的办法。
# from_string 的脚本落在临时目录里，所以得自己把项目根塞进 sys.path。
_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SIDEBAR_SCRIPT = """
import sys
sys.path.insert(0, {root!r})
import streamlit as st
from frames.sidebar import backtrader_selector_ui
st.session_state["params"] = backtrader_selector_ui().model_dump()
""".format(root=str(_ROOT))


class CommissionUnitTest(unittest.TestCase):
    """万分之 N -> 比例"""

    def test_ten_thousandth_becomes_fraction(self):
        """万3 = 0.0003"""
        self.assertEqual(commission_fee_of(3), 0.0003)
        self.assertEqual(commission_fee_of(2.5), 0.00025)

    def test_zero_stays_zero(self):
        """免佣要能填 0，别被当成「没填」"""
        self.assertEqual(commission_fee_of(0), 0.0)

    def test_default_keeps_the_old_rate(self):
        """默认值仍然是原来的千一（万10），换单位不该顺手把费率也改了

        佣金一变，同一组参数的收益率就跟着变，跟以前的回测结果没法比了。
        这个用例红了说明默认费率被动过 —— 要么是有意的（那就连同 readme 一起改），
        要么是手滑。
        """
        self.assertEqual(DEFAULT_COMMISSION, 10.0)
        self.assertEqual(commission_fee_of(DEFAULT_COMMISSION), 0.001)

    def test_unit_is_ten_thousand(self):
        """换算基数就是一万，不是一千也不是十万"""
        self.assertEqual(COMMISSION_IN_TEN_THOUSAND, 10000.0)


class DetailedModeTest(unittest.TestCase):
    """「详细模式」开关：关着 = 免佣 + 全仓 + 本金给足，开着才给本金/佣金/股数三个框"""

    def setUp(self):
        self.at = AppTest.from_string(_SIDEBAR_SCRIPT)
        self.at.run()
        self.assertEqual(list(self.at.exception), [], "侧边栏脚本自己抛异常了")

    def params(self) -> dict:
        return self.at.session_state["params"]

    def input_of(self, label: str):
        """按标签找数字框 —— 不按下标，下标会随控件增减而错位"""
        for widget in self.at.number_input:
            if widget.label == label:
                return widget
        return None

    def test_plain_mode_is_the_default(self):
        """默认关着：佣金 0、全仓、本金走 DEFAULT_CASH，那三个框根本不渲染"""
        toggle = self.at.toggle[0]
        self.assertFalse(toggle.value, "详细模式默认必须是关的")
        self.assertEqual(self.params()["commission_fee"], 0.0)
        self.assertTrue(self.params()["full_position"])
        self.assertEqual(self.params()["start_cash"], DEFAULT_CASH)
        self.assertIsNone(self.input_of("初始资金"), "关着的时候不该出现本金框")
        self.assertIsNone(self.input_of("佣金（万分之）"), "关着的时候不该出现佣金框")
        self.assertIsNone(self.input_of("每次交易股数"), "关着的时候不该出现股数框")
        self.assertIn("佣金 0", " ".join(c.value for c in self.at.caption))

    def test_detailed_mode_restores_the_three_inputs(self):
        """打开：本金按默认值透传，佣金按万10 换算成 0.001，股数用默认值，全仓关掉"""
        self.at.toggle[0].set_value(True).run()
        self.assertEqual(list(self.at.exception), [])
        self.assertIsNotNone(self.input_of("初始资金"))
        self.assertIsNotNone(self.input_of("佣金（万分之）"))
        self.assertIsNotNone(self.input_of("每次交易股数"))
        self.assertEqual(self.params()["start_cash"], DEFAULT_CASH)
        self.assertEqual(self.params()["commission_fee"], commission_fee_of(DEFAULT_COMMISSION))
        self.assertEqual(self.params()["commission_fee"], 0.001)
        self.assertEqual(self.params()["stake"], DEFAULT_STAKE)
        self.assertFalse(self.params()["full_position"])
        self.assertEqual([c.value for c in self.at.caption], [], "打开后那句说明就该收起来")

    def test_turning_the_toggle_back_off_forgets_the_hidden_inputs(self):
        """改过本金和股数再关掉开关，两个值都必须回到默认值

        关掉时那三个框不渲染，值只能在侧边栏里定死。要是直接从 session_state 里读
        上一轮留下的 500，页面上看不见它、回测却还按 500 股在跑 —— 而 full_position
        分支压根不看 stake，所以连回测结果都不会变，静默地错。

        本金更绕一层：关掉后 run_backtrader 会拿它当**下限**去兜底（见
        full_position_cash），留下的 100 本身不会坏事；但页面上那句说明写的是
        「本金自动给足」，实际却把一个看不见的旧值传了下去，回测里全仓的绝对金额
        跟着变 —— 同一个开关状态、两次不同的结果。
        """
        self.at.toggle[0].set_value(True).run()
        self.input_of("每次交易股数").set_value(500).run()
        self.input_of("初始资金").set_value(100).run()
        self.assertEqual(self.params()["stake"], 500, "前置条件：这一轮确实改成了 500")
        self.assertEqual(self.params()["start_cash"], 100, "前置条件：这一轮确实改成了 100")

        self.at.toggle[0].set_value(False).run()
        self.assertEqual(list(self.at.exception), [])
        self.assertEqual(self.params()["stake"], DEFAULT_STAKE)
        self.assertEqual(self.params()["start_cash"], DEFAULT_CASH)
        self.assertEqual(self.params()["commission_fee"], 0.0)
        self.assertTrue(self.params()["full_position"])
