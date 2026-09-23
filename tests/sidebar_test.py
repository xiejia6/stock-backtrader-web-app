"""侧边栏填的是「万分之几」，喂给 backtrader 的必须是比例

不联网：这一层只做单位换算，但差一个数量级是看不出来的 —— 万3 写成 0.003
（千三）回测照样跑完、收益率看上去也合理，就是每笔都多收了十倍佣金。
"""

import unittest

from frames.sidebar import (
    COMMISSION_IN_TEN_THOUSAND,
    DEFAULT_COMMISSION,
    commission_fee_of,
)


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
