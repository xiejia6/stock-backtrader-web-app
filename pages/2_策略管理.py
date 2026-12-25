"""受信管理员的在线策略编辑器。所有可执行校验均在 worker 内完成。"""

import hmac
import os
from uuid import uuid4

import pandas as pd
import streamlit as st
from code_editor import code_editor
from streamlit_echarts import st_pyecharts

from charts import draw_equity_curve
from frames import akshare_selector_ui, backtrader_selector_ui
from strategy import catalog as library
from strategy.runtime import model_for, request, trial
from utils.data import to_backtrader_df
from utils.labels import display_name
from utils.processing import gen_market_data, run_equity_curve

st.set_page_config(page_title="策略管理", page_icon="📚", layout="wide")
state = st.session_state
TEMPLATE = """class Strategy(BaseStrategy):
    params = (("period", 15),)

    def __init__(self):
        self.order = None
        self.ma = bt.ind.SMA(self.data.close, period=self.p.period)

    def next(self):
        if self.order:
            return
        if not self.position and self.data.close[0] > self.ma[0]:
            self.order = self.buy()
        elif self.position and self.data.close[0] < self.ma[0]:
            self.order = self.close()
"""


def finish(message=""):
    state.pop("editing_strategy", None)
    state["strategy_message"] = message
    st.rerun()


def authenticate():
    secret = os.getenv("STRATEGY_ADMIN_TOKEN", "")
    if not secret:
        st.info("尚未开启策略编辑。请为服务设置 STRATEGY_ADMIN_TOKEN 后重启，已有回测和监控可照常运行。")
        return False
    if state.get("strategy_admin"):
        if st.sidebar.button("退出策略管理"):
            state.pop("strategy_admin")
            finish()
        return True
    with st.form("strategy_login", clear_on_submit=True):
        token = st.text_input("管理员口令", type="password")
        if st.form_submit_button("进入策略管理", type="primary"):
            if hmac.compare_digest(token.encode(), secret.encode()):
                state["strategy_admin"] = True
                st.rerun()
            st.error("口令错误")
    return False


def begin(code="", row=None, copy=False):
    definition = (
        (row["draft"] or row["live"]).model_copy(deep=True)
        if row
        else library.Definition(
            title="",
            source=TEMPLATE,
            params=[dict(name="period", label="均线周期", type="int", default=15, min=10, max=31, step=1)],
        )
    )
    if copy:
        definition.title += " 副本"
    state["editing_strategy"] = dict(
        code="" if copy else code,
        revision=row["revision"] if row and not copy else None,
        definition=definition,
        key=uuid4().hex,
    )
    st.rerun()


def render_list():
    rows = library.catalog()
    head, add = st.columns([5, 1])
    head.caption("停用后不再提供新回测或新任务，已绑定版本的监控继续运行。复制和编辑优先使用草稿。")
    if add.button("＋ 新建策略", type="primary", use_container_width=True):
        begin()
    for code, row in rows.items():
        live = row["live"]
        draft = row["draft"]
        with st.container(border=True):
            title, edit, copy, action = st.columns([5, 1, 1, 1])
            title.subheader((live or draft).title or code)
            status = ("已启用" if row["enabled"] else "已停用") if live else "未发布"
            title.caption(
                f"{code}  ·  {status}" + (f"  ·  V{row['version']}" if live else "") + ("  ·  有草稿" if draft else "")
            )
            if edit.button("编辑", key="edit_" + code, use_container_width=True):
                begin(code, row)
            if copy.button("复制", key="copy_" + code, use_container_width=True):
                begin(code, row, True)
            if live and action.button(
                "停用" if row["enabled"] else "启用", key="toggle_" + code, use_container_width=True
            ):
                library.change(code, row["revision"], "disable" if row["enabled"] else "enable")
                finish(f"{code} 状态已更新")
            if (live or draft).description:
                st.text((live or draft).description)
            if live:
                with st.expander("版本历史 · " + code):
                    versions = dict(library.history(code))
                    version = st.selectbox(
                        "查看版本", list(versions), format_func=lambda v: f"V{v} · {versions[v]}", key="history_" + code
                    )
                    item = library.version_of(code, version)
                    st.text(item.title + "  " + item.description)
                    if item.params:
                        st.dataframe(item.params, hide_index=True)
                    st.code(item.source, language="python", line_numbers=True)
                    if version != row["version"]:
                        st.caption("回滚会追加一个新版本，保留当前草稿和既有监控绑定。")
                        if st.button(f"回滚到 V{version} 并发布为 V{row['version']+1}", key="restore_" + code):
                            library.change(code, row["revision"], "rollback", version)
                            finish(f"{code} 已回滚")
            if draft:
                with st.expander(("放弃草稿" if live else "删除策略") + " · " + code):
                    st.warning("删除后无法恢复这份草稿。")
                    if st.button("确认放弃草稿" if live else "确认删除策略", key="delete_" + code):
                        library.change(code, row["revision"], "discard" if live else "delete")
                        finish(f"{code} 草稿已删除")


def parameters(definition, key):
    st.subheader("参数配置")
    st.caption("修改 params 后点击「检查代码并识别参数」。默认值来自代码，用于监控和试跑。回测按区间取值，不含最大值。")
    if not definition.params:
        st.info("当前没有可调参数，将按固定逻辑运行一次。")
    for p in definition.params:
        prefix = key + p["name"]
        name, label, lo, hi, step = st.columns([2, 2, 1, 1, 1])
        name.text_input("参数 / 默认值", f"{p['name']} = {p['default']}", disabled=True, key=prefix + "-name")
        p["label"] = label.text_input("展示名", p["label"], key=prefix + "-label")
        for col, field, text in [(lo, "min", "最小值"), (hi, "max", "最大值"), (step, "step", "步长")]:
            p[field] = col.number_input(text, value=p[field], step=1, key=prefix + "-" + field)


def preview(definition, real, ak, bt):
    definition.validate_grid()
    if real:
        if request("check", definition.source) != definition.defaults:
            raise ValueError("请重新识别参数")
        try:
            market = gen_market_data(ak)
        except Exception as exc:
            raise ValueError(f"获取行情失败 {type(exc).__name__}，请检查股票代码或网络") from None
        if market.df.empty:
            raise ValueError("所选区间没有行情，请调整侧边栏配置")
        strategy = model_for("Preview", 0, definition.defaults, definition)
        result = run_equity_curve(to_backtrader_df(market.df), strategy, bt)
        st_pyecharts(draw_equity_curve(result.curve, result.trades), height="360px")
        stats = result.stats._asdict()
    else:
        result = trial(definition)
        curve = pd.DataFrame(**result["curve"])
        curve.index = pd.to_datetime(curve.index)
        st_pyecharts(draw_equity_curve(curve, pd.DataFrame(**result["trades"])), height="360px")
        stats = result["stats"]
    st.caption(
        f"默认参数 · 总收益 {stats['total_return']:.2f}% · 最大回撤 {stats['max_drawdown']:.2f}% · 已平仓 {stats['trade_count']} 笔"
    )


def code_action(context):
    """按钮与源代码由编辑器在同一条消息提交，避免快速点击保存了旧文本。"""
    definition = context["definition"]
    buttons = []
    for i, (label, action, icon) in enumerate(
        [
            ("发布新版本", "publish", "UploadCloud"),
            ("测试回测", "test", "Play"),
            ("保存草稿", "draft", "Save"),
            ("检查代码并识别参数", "check", "Check"),
        ]
    ):
        buttons.append(
            dict(
                name=label,
                feather=icon,
                hasText=True,
                showWithIcon=True,
                alwaysOn=True,
                primary=action == "publish",
                commands=[["response", action]],
                style={"bottom": "0.3rem", "right": f"{i*7.8+0.6}rem"},
            )
        )
    event = code_editor(
        definition.source,
        lang="python",
        height="420px",
        buttons=buttons,
        key=context["key"],
        props={"showGutter": True},
        options={"showLineNumbers": True, "showPrintMargin": False, "fontSize": 15, "tabSize": 4, "scrollPastEnd": 0.3},
    )
    if not event["id"] or event["id"] == context.get("last_event"):
        return None
    context["last_event"] = event["id"]
    definition.source = event["text"]
    return "check" if event["type"] == "submit" else event["type"]


def editor(context, ak, bt):
    key = context["key"]
    definition = context["definition"]
    if st.button("← 返回列表", help="未保存的修改会丢失"):
        finish()
    left, right = st.columns(2)
    code = left.text_input(
        "策略编码", context["code"], disabled=bool(context["code"]), max_chars=48, key=key + "code"
    ).strip()
    definition.title = right.text_input("策略名称", definition.title, key=key + "title").strip()
    definition.description = st.text_input("策略描述", definition.description, key=key + "desc")
    st.caption(
        "定义 Strategy(BaseStrategy) 和 next(self)。已提供 bt.ind、bt.indicators、deque、sqrt。仅支持整数参数，不支持 import。"
    )
    action = code_action(context)
    parameters(definition, key)
    if action == "check":
        defaults = request("check", definition.source)
        previous = {p["name"]: p for p in definition.params}
        definition.params = [
            dict(
                previous.get(
                    name, dict(type="int", name=name, label=display_name(name), min=value, max=value + 1, step=1)
                ),
                default=value,
            )
            for name, value in defaults.items()
        ]
        state["strategy_message"] = f"代码检查通过，已识别 {len(defaults)} 个参数"
        st.rerun()
    st.divider()
    real = st.checkbox("试跑使用侧边栏真实行情")
    st.caption("试跑不发邮件。发布前自动用 360 根模拟日线检查默认参数回测和监控信号。")
    if action == "draft":
        library.save(code, definition, context["revision"])
        finish(f"{code} 草稿已保存")
    if action == "test":
        with st.spinner("正在试跑默认参数…"):
            preview(definition, real, ak, bt)
    if action == "publish":
        with st.spinner("正在验证回测和监控…"):
            library.save(code, definition, context["revision"], publish=True)
        finish(f"{code} 发布成功，已有监控仍使用绑定版本")


st.title("策略管理")
if authenticate():
    if message := state.pop("strategy_message", None):
        st.success(message)
    try:
        if "editing_strategy" in state:
            ak = akshare_selector_ui()
            bt = backtrader_selector_ui()
            editor(state["editing_strategy"], ak, bt)
        else:
            render_list()
    except ValueError as exc:
        st.error(str(exc))
