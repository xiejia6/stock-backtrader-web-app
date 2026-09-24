import datetime

import streamlit as st

from utils.labels import ADJUST_LABELS, PERIOD_LABELS
from utils.schemas import AkshareParams, BacktraderParams

# 打开页面就能看到东西的默认值：平安银行 + 近三年。
# 取数窗口和回测窗口用同一个区间 —— 回测的 fromdate 只是过滤数据源，
# 取数只取三年、回测却从 2000 年开始的话，实际区间还是被取数卡在三年。
DEFAULT_SYMBOL = "000001"
DEFAULT_YEARS = 3

# 佣金按「万分之几」填。券商的报价本来就是万2.5、万3这么说的，直接填那个数字比填比例
# 少四个 0，也不用数小数点后头有几个零（0.00025 到底几个 0，看一眼是数不清的）。
# 存进 BacktraderParams 的仍然是比例 —— backtrader 那边、已有的回测记录和测试都不用跟着改。
COMMISSION_IN_TEN_THOUSAND = 10000.0
# 默认万10（= 原来的 0.001，千一）。
# 换单位时**刻意没动这个数**：佣金一变，同一组参数的收益率就跟着变，跟以前的回测结果
# 没法比了。想改成现在的常见费率（万2.5~万3）就把这里调成 2.5 或 3。
DEFAULT_COMMISSION = 10.0
# 「详细模式」关着时用的股数。那档根本用不上 stake（下单量由 FullPositionSizer 定），
# 但 BacktraderParams 里得有这个字段，而且它**参与缓存键** —— 得是个定值，
# 否则每轮 rerun 都可能端出不同的 stake、白白错过缓存。
DEFAULT_STAKE = 100
# 「详细模式」关着时用的本金。那一档的本金只是**下限**：run_backtrader 会按行情把它抬到
# "最贵那根 bar 也买得起一手"之上（见 utils/processing.full_position_cash），所以它
# **不参与"能不能成交"的判断** —— 填小了的唯一后果是全仓的绝对金额小一点。
# 同样参与缓存键，得是定值。
DEFAULT_CASH = 100000.0


def commission_fee_of(per_ten_thousand: float) -> float:
    """万分之 N -> 比例（万3 = 0.0003）

    抽成函数是为了让这个换算只有一个说法：界面上填的是万分之，喂给 backtrader 的必须是
    比例，中间差着四个数量级，写错一处就是佣金整体差 10 倍 —— 而回测结果看上去照样合理，
    不会报错。
    """
    return per_ten_thousand / COMMISSION_IN_TEN_THOUSAND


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
    """数据源配置那一栏

    函数名和 AkshareParams 都是遗留的：取数早就不走 akshare 了（见 utils/schemas.py
    那段说明），但这个名字牵着 frames/__init__.py、backtrader_app.py 和测试，
    为一个内部名字改一圈不划算。

    :return: AkshareParams
    """
    st.sidebar.markdown("# 数据源配置")
    symbol = st.sidebar.text_input(
        "股票代码",
        value=DEFAULT_SYMBOL,
        help="6 位代码：股票如 600519 / 000001，ETF 如 515080（沪市）/ 159915（深市），"
        "填代码即可、不用选类型 —— 市场按前几位判定。北交所（4 / 8 / 92 开头）取数接口"
        "不支持，会直接报错；ETF 的历史只能追到 2026-01-05，更早的区间会自动夹到那天，"
        "见 readme 的「标的范围」",
    )
    # format_func 只改下拉里显示的文字，返回的仍是 daily / weekly / monthly，
    # 这几个值要原样透传给取数接口（它认的是 d / w / m 的映射，见 utils/data.py），不能翻译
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
    # 默认关。关着的时候只有区间是必答的，其余全按最省事的一套来：免佣、按可用资金全仓
    # 买入、本金按行情给足 —— 想知道"这个策略到底行不行"，这几个数就够；本金、佣金和股数
    # 都是调参时才关心的。
    detailed = st.sidebar.toggle("详细模式", value=False)
    if detailed:
        start_cash = st.sidebar.number_input(
            "初始资金",
            min_value=0,
            value=int(DEFAULT_CASH),
            step=10000,
            help="这一档填多少就是多少：本金不够一手时那笔单子根本不会下出去，"
            "结果会变成「一笔都不成交、指标全 0」。关掉详细模式则由系统按行情给足",
        )
        # format 必须显式写，而且要和 step 对齐：Streamlit 对 float 的默认格式是 "%0.2f"
        # （streamlit/elements/widgets/number_input.py 里是 `format = "%d" if int_value else "%0.2f"`），
        # 显示精度比 step 粗的话，按钮每下都在动、只是看不出来 —— 这个坑在佣金这个框上真踩过。
        commission = st.sidebar.number_input(
            "佣金（万分之）",
            min_value=0.0,
            max_value=100.0,
            value=DEFAULT_COMMISSION,
            step=0.1,
            format="%.1f",
            help="填万分之几，一位小数：万3就填 3、万2.5填 2.5。现在券商多是万2.5~万3，"
            "老账户可能到万10。「单笔最低5元」不建模，这里一律按成交额比例收",
        )
        commission_fee = commission_fee_of(commission)
        stake = st.sidebar.number_input("每次交易股数", min_value=0, value=DEFAULT_STAKE, step=10)
    else:
        # 收起时那三个框**不渲染**，所以值只能在这里定死 —— 页面上看不见的东西
        # 不该还在背后起作用（比如上次打开详细模式时改过的 stake 留在 session_state 里）。
        st.sidebar.caption("佣金 0 · 按可用资金全仓买入 · 本金自动给足（不影响能否成交）")
        start_cash = DEFAULT_CASH
        commission_fee = 0.0
        stake = DEFAULT_STAKE
    return BacktraderParams(
        start_date=start_date,
        end_date=end_date,
        start_cash=start_cash,
        commission_fee=commission_fee,
        stake=stake,
        full_position=not detailed,
    )
