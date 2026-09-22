import datetime

import streamlit as st

from utils.labels import ADJUST_LABELS, PERIOD_LABELS
from utils.schemas import AkshareParams, BacktraderParams

# 打开页面就能看到东西的默认值：平安银行 + 近三年。
# 取数窗口和回测窗口用同一个区间 —— 回测的 fromdate 只是过滤数据源，
# 取数只取三年、回测却从 2000 年开始的话，实际区间还是被取数卡在三年。
DEFAULT_SYMBOL = "000001"
DEFAULT_YEARS = 3


def years_ago(years: int) -> datetime.date:
    """今天的 N 年前

    不用 dateutil.relativedelta：它不是本项目的直接依赖（只是 pandas 顺带拉进来的），
    为一行减年份不值得写进 requirements。2 月 29 日要退回 28 日，否则构造 date 会抛。
    """
    today = datetime.date.today()
    try:
        return today.replace(year=today.year - years)
    except ValueError:
        return today.replace(year=today.year - years, day=28)


def akshare_selector_ui() -> AkshareParams:
    """akshare params

    :return: AkshareParams
    """
    st.sidebar.markdown("# 数据源配置")
    symbol = st.sidebar.text_input(
        "股票代码",
        value=DEFAULT_SYMBOL,
        help="6 位代码：股票如 600519 / 000001，沪市 ETF 如 515080 / 510300（5 开头会自动换接口）",
    )
    # format_func 只改下拉里显示的文字，返回的仍是 daily / weekly / monthly，
    # 这几个值要原样透传给 akshare，不能翻译
    period = st.sidebar.selectbox(
        "数据周期", ("daily", "weekly", "monthly"), format_func=lambda p: PERIOD_LABELS.get(p, p)
    )
    start_date = st.sidebar.date_input("开始日期", years_ago(DEFAULT_YEARS))
    start_date = start_date.strftime("%Y%m%d")
    end_date = st.sidebar.date_input("结束日期", datetime.datetime.today())
    end_date = end_date.strftime("%Y%m%d")
    adjust = st.sidebar.selectbox("复权方式", ("qfq", "hfq", ""), format_func=lambda a: ADJUST_LABELS.get(a, a))
    return AkshareParams(
        symbol=symbol,
        period=period,
        start_date=start_date,
        end_date=end_date,
        adjust=adjust,
    )


def backtrader_selector_ui() -> BacktraderParams:
    """backtrader params

    :return: BacktraderParams
    """
    st.sidebar.markdown("# 回测配置")
    start_date = st.sidebar.date_input("回测开始日期", years_ago(DEFAULT_YEARS))
    end_date = st.sidebar.date_input("回测结束日期", datetime.datetime.today())
    start_cash = st.sidebar.number_input("初始资金", min_value=0, value=100000, step=10000)
    commission_fee = st.sidebar.number_input("交易佣金比例", min_value=0.0, max_value=1.0, value=0.001, step=0.0001)
    stake = st.sidebar.number_input("每次交易股数", min_value=0, value=100, step=10)
    return BacktraderParams(
        start_date=start_date,
        end_date=end_date,
        start_cash=start_cash,
        commission_fee=commission_fee,
        stake=stake,
    )
