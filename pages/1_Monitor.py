"""定时监控配置页

任务 = 固定股票 + 一组定参策略 + 一条 cron。到点跑一遍完整历史回测，
看最后一根 bar 上策略会不会动手，是买卖点就发邮件。
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st

from charts import render_test_chart
from monitor import notify, runner, store
from monitor.scheduler import get_scheduler, next_run_time, sync_jobs, validate_cron
from monitor.schemas import JobConfig, RunRecord, SmtpConfig
from strategy import MaCrossStrategy, MaStrategy
from utils.labels import STRATEGY_LABELS

st.set_page_config(page_title="定时监控", page_icon=":alarm_clock:", layout="wide")

STRATEGIES = {"Ma": MaStrategy, "MaCross": MaCrossStrategy}

PERIODS = ("daily", "weekly", "monthly")
ADJUSTS = {"前复权": "qfq", "后复权": "hfq", "不复权": ""}
NOTIFY_MODES = {"只在出现新买卖信号时发": "signal", "每次执行都发（日报）": "always"}

# 常见邮箱的 SMTP 参数，省得去查端口和加密方式。授权码/密码仍然要自己填：
# 这些都是各家自己的服务器，没有"公用发件通道"这回事。
SMTP_PRESETS = {
    "自定义": None,
    "QQ邮箱": ("smtp.qq.com", 465, True),
    "163邮箱": ("smtp.163.com", 465, True),
    "126邮箱": ("smtp.126.com", 465, True),
    "Gmail": ("smtp.gmail.com", 465, True),
    "Outlook": ("smtp-mail.outlook.com", 587, False),
    "阿里云企业邮箱": ("smtp.qiye.aliyun.com", 465, True),
}

# 常用的几个触发点，省得手写 cron。键是给人看的说明，值是 5 段式表达式。
CRON_PRESETS = {
    "每个交易日 15:30（收盘后）": "30 15 * * 1-5",
    "每个交易日 09:35（开盘后）": "35 9 * * 1-5",
    "每周一 09:00": "0 9 * * 1",
    "每天 15:30": "30 15 * * *",
    "每小时整点": "0 * * * *",
}
CUSTOM_CRON = "自定义（选这个后直接改下面的表达式）"
# 新建任务时的默认触发点：A 股收盘后，工作日
DEFAULT_CRON_PRESET = "每个交易日 15:30（收盘后）"

store.init_db()
# 本地 `streamlit run` 时调度器随首个页面加载启动；Docker 走 serve.py 提前启动
get_scheduler()


def strategy_defaults(name: str) -> Dict[str, Any]:
    """策略类上声明的参数默认值。printlog 是调试开关，不进配置。

    这里在**类**上取参数，只能用 _getitems()；_getkwargs() 是实例方法，
    类上调用会抛 "missing 1 required positional argument: 'self'"。
    """
    return {k: v for k, v in STRATEGIES[name].params._getitems() if k != "printlog"}


def cron_preset_of(expression: str) -> str:
    """反查这条 cron 对应哪个预设，没有匹配的就是自定义"""
    for label, value in CRON_PRESETS.items():
        if value == expression:
            return label
    return CUSTOM_CRON


def index_of(options, value, default: int = 0) -> int:
    """在选项列表里定位当前值，找不到就用默认下标"""
    options = list(options)
    return options.index(value) if value in options else default


def label_of(mapping: Dict[str, Any], value: Any) -> str:
    """在 {标签: 值} 里反查某个值对应的标签，查不到就用第一个"""
    for label, val in mapping.items():
        if val == value:
            return label
    return next(iter(mapping))


def widget_key(field: str, target: Any, nonce: int) -> str:
    """按「编辑目标 + 表单轮次」隔离控件 key

    保存成功后 nonce 会 +1，下次渲染就是全新的一批控件，
    不会再读到上一次输入的残留值。
    """
    return f"job_{target}_{nonce}_{field}"


def apply_cron_preset(target: Any, nonce: int) -> None:
    """选了 cron 预设就把表达式填进下面的输入框

    必须写成 on_change 回调：表达式输入框一旦有了 key，它的 session_state
    就归用户所有，再改 value= 是无效的。
    """
    preset = st.session_state[widget_key("cron_preset", target, nonce)]
    expression = CRON_PRESETS.get(preset)
    if expression:
        st.session_state[widget_key("cron", target, nonce)] = expression


def signal_label(signal: Optional[str]) -> str:
    """BUY/SELL/NONE 转成邮件里用的中文说法，让页面和邮件口径一致"""
    return notify.SIGNAL_LABELS.get(signal, signal or "-")


def parse_recipients(raw: str) -> List[str]:
    """把输入框里的收件地址拆成列表

    中英文逗号都认：中文输入法下逗号几乎总是全角的，只按半角切会把
    "a@x.com，b@x.com" 当成一个地址，发信时直接报错。
    """
    return [addr.strip() for addr in raw.replace("，", ",").split(",") if addr.strip()]


def render_run_result(record: Optional[RunRecord]) -> None:
    """显示一次执行的结果"""
    if record is None:
        st.error("任务不存在")
        return
    if record.status == "error":
        st.error(f"执行失败：{record.message}")
        return
    icon = {"BUY": "🔴", "SELL": "🟢"}.get(record.signal, "⚪")
    st.success(
        f"{icon} {signal_label(record.signal)} ｜ 信号日 {record.bar_date or '-'} ｜ "
        f"信号价 {record.price or '-'} ｜ {record.message}"
    )


def render_job_form(job: Optional[JobConfig], nonce: int) -> None:
    """新建 / 编辑任务表单

    Args:
        job: None 表示新建，否则是待编辑的任务
        nonce: 表单轮次，见 widget_key
    """
    target = job.id if job else "new"
    editing = job is not None

    # 策略和 cron 放在 form 外面。form 内的控件改动要等提交才生效，
    # 放里面会导致「切换策略后参数输入框不跟着变」「选预设填不进 cron」。
    # format_func 只改显示，返回的仍是 Ma / MaCross —— 这个键要拼成类名。
    strategy_key = st.selectbox(
        "策略",
        list(STRATEGIES),
        index=index_of(STRATEGIES, job.strategy if editing else "Ma"),
        key=widget_key("strategy", target, nonce),
        format_func=lambda k: STRATEGY_LABELS.get(k, k),
        help="下拉里的参数会跟着策略变，填入的是定参（不是寻优区间）",
    )

    st.markdown("**触发时间**")
    current_cron = job.cron if editing else CRON_PRESETS[DEFAULT_CRON_PRESET]
    col_preset, col_cron = st.columns([1, 2])
    with col_preset:
        st.selectbox(
            "常用预设",
            [CUSTOM_CRON] + list(CRON_PRESETS),
            index=index_of([CUSTOM_CRON] + list(CRON_PRESETS), cron_preset_of(current_cron)),
            key=widget_key("cron_preset", target, nonce),
            on_change=apply_cron_preset,
            args=(target, nonce),
        )
    with col_cron:
        cron = st.text_input(
            "cron 表达式（分 时 日 月 周，按 Asia/Shanghai）",
            value=current_cron,
            key=widget_key("cron", target, nonce),
            help="设在交易时段内的话，行情接口返回的当天 bar 收盘前一直在变，"
            "信号可能在当天反复翻转；收盘后（如默认的 15:30）判定更稳。",
        )

    with st.form(f"job_form_{target}_{nonce}"):
        col1, col2, col3 = st.columns(3)
        with col1:
            name = st.text_input(
                "任务名",
                value=job.name if editing else "",
                key=widget_key("name", target, nonce),
                help="唯一标识，用于日志和邮件里区分任务",
            )
            symbol = st.text_input(
                "股票代码",
                value=job.symbol if editing else "",
                key=widget_key("symbol", target, nonce),
                help="6 位 A 股代码，如 600519",
            )
        with col2:
            period = st.selectbox(
                "数据周期",
                PERIODS,
                index=index_of(PERIODS, job.period if editing else "daily"),
                key=widget_key("period", target, nonce),
            )
            adjust = st.selectbox(
                "复权方式",
                list(ADJUSTS),
                index=index_of(list(ADJUSTS), label_of(ADJUSTS, job.adjust if editing else "qfq")),
                key=widget_key("adjust", target, nonce),
            )
        with col3:
            notify_label = st.selectbox(
                "发信时机",
                list(NOTIFY_MODES),
                index=index_of(
                    list(NOTIFY_MODES),
                    label_of(NOTIFY_MODES, job.notify_mode if editing else "signal"),
                ),
                key=widget_key("notify_mode", target, nonce),
            )
            lookback_days = st.number_input(
                "回看天数",
                value=int(job.lookback_days if editing else 500),
                min_value=60,
                max_value=5000,
                step=50,
                key=widget_key("lookback_days", target, nonce),
                help="喂给回测的历史长度。太短指标不充分，太长每次拉数据变慢",
            )

        recipients = st.text_input(
            "收件地址",
            value=", ".join(job.recipients if editing else []),
            key=widget_key("recipients", target, nonce),
            help="多个地址用英文逗号分隔。留空则用「邮件设置」里的默认收件人；"
            "填了就以这里为准 —— 收件人跟着任务走，不同股票可以发给不同的人。",
        )

        st.markdown("**策略参数**")
        defaults = strategy_defaults(strategy_key)
        saved_params = job.params if editing else {}
        param_cols = st.columns(max(len(defaults), 1))
        params: Dict[str, Any] = {}
        for i, (pname, pdefault) in enumerate(defaults.items()):
            with param_cols[i]:
                params[pname] = int(
                    st.number_input(
                        pname,
                        value=int(saved_params.get(pname, pdefault)),
                        min_value=1,
                        step=1,
                        key=widget_key(f"param_{pname}", target, nonce),
                    )
                )

        submitted = st.form_submit_button("保存修改" if editing else "保存任务", type="primary")

    if not submitted:
        return

    if not name.strip():
        st.error("任务名不能为空")
        return
    if not symbol.strip():
        st.error("股票代码不能为空")
        return
    params = params or strategy_defaults(strategy_key)
    if error := validate_cron(cron):
        st.error(f"cron 表达式无效：{error}")
        return

    try:
        store.save_job(
            JobConfig(
                id=job.id if editing else None,
                name=name.strip(),
                enabled=job.enabled if editing else True,
                symbol=symbol.strip(),
                period=period,
                adjust=ADJUSTS[adjust],
                strategy=strategy_key,
                params=params,
                cron=cron.strip(),
                notify_mode=NOTIFY_MODES[notify_label],
                recipients=parse_recipients(recipients),
                lookback_days=int(lookback_days),
            )
        )
    except ValueError as e:
        st.error(str(e))
        return

    sync_jobs()
    st.session_state["job_form_nonce"] = nonce + 1
    st.session_state["flash"] = f"任务「{name.strip()}」已保存"
    st.session_state.pop("editing_job_id", None)
    st.rerun()


def render_job_list() -> None:
    """任务总览表格"""
    jobs = store.list_jobs()
    if not jobs:
        st.info("还没有任务，在下面新建一个。")
        return

    rows = []
    for job in jobs:
        last = store.last_run(job.id)
        if last is None:
            last_status, last_signal, notified = "-", "-", "-"
        else:
            last_status = last.started_at
            last_signal = signal_label(last.signal) if last.status == "ok" else "执行失败"
            notified = "是" if last.notified else "否"
        rows.append(
            {
                "任务": job.name,
                "代码": job.symbol,
                "策略": STRATEGY_LABELS.get(job.strategy, job.strategy),
                "参数": ", ".join(f"{k}={v}" for k, v in job.params.items()),
                "收件人": ", ".join(job.recipients) or "（用默认）",
                "cron": job.cron,
                "启用": "是" if job.enabled else "否",
                "下次触发": next_run_time(job.id) or "-",
                "上次执行": last_status,
                "上次信号": last_signal,
                "已通知": notified,
            }
        )
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)


def render_job_actions() -> None:
    """选中一个任务后的操作：启停 / 立即运行 / 编辑 / 删除"""
    jobs = store.list_jobs()
    if not jobs:
        return

    by_name = {j.name: j for j in jobs}
    selected_name = st.selectbox("选择任务进行操作", list(by_name), key="job_action_select")
    job = by_name[selected_name]

    col_toggle, col_run, col_edit, col_del = st.columns(4)
    with col_toggle:
        if st.button("停用" if job.enabled else "启用", key="btn_toggle"):
            store.set_job_enabled(job.id, not job.enabled)
            sync_jobs()
            st.session_state["flash"] = f"任务「{job.name}」已{'启用' if not job.enabled else '停用'}"
            st.rerun()
    with col_run:
        run_now = st.button("立即运行", key="btn_run", type="primary")
    with col_edit:
        if st.button("编辑", key="btn_edit"):
            st.session_state["editing_job_id"] = job.id
            st.rerun()
    with col_del:
        if st.button("删除", key="btn_del"):
            st.session_state["confirm_delete"] = job.id

    if st.session_state.get("confirm_delete") == job.id:
        # 删除会连带清掉执行记录和已通知信号台账，问一句再动手
        st.warning(f"确认删除任务「{job.name}」？它的执行记录和已通知信号台账会一并删除。")
        col_yes, col_no, _ = st.columns([1, 1, 4])
        if col_yes.button("确认删除", key="btn_del_yes", type="primary"):
            store.delete_job(job.id)
            sync_jobs()
            st.session_state.pop("confirm_delete", None)
            st.session_state.pop("editing_job_id", None)
            st.session_state["flash"] = f"任务「{job.name}」已删除"
            st.rerun()
        if col_no.button("取消", key="btn_del_no"):
            st.session_state.pop("confirm_delete", None)
            st.rerun()

    if run_now:
        with st.spinner(f"正在执行「{job.name}」…（拉行情 + 跑回测，约 5～20 秒）"):
            record = runner.execute_job(job.id, trigger="manual")
        render_run_result(record)


def smtp_preset_of(host: str) -> str:
    """反查保存的服务器地址对应哪个预设，匹配不上就是自定义"""
    for label, preset in SMTP_PRESETS.items():
        if preset and preset[0] == host:
            return label
    return "自定义"


def render_smtp_tab() -> None:
    """SMTP 配置与测试发信"""
    smtp = store.load_smtp()
    st.caption(
        "发件用的是某个具体的邮箱账号，没有「公用发件通道」这回事 —— 免费开放的中继早被垃圾邮件"
        "用滥、全给封了。最省事的是拿自己已有的邮箱开 SMTP（QQ/163 等要给的是授权码，不是登录密码）。"
    )
    st.caption("密码优先读环境变量 `SMTP_PASSWORD`：容器部署时用它注入，就不必把密码落到 SQLite 里。")

    # 选预设只改下面几个输入框的初始值，不改已保存的配置；不改的话按自定义手填
    preset_label = st.selectbox(
        "邮箱服务商",
        list(SMTP_PRESETS),
        index=index_of(list(SMTP_PRESETS), smtp_preset_of(smtp.host)),
        key="smtp_preset",
        help="选一个自动填好服务器 / 端口 / SSL，账号密码仍然要自己填",
    )
    preset = SMTP_PRESETS[preset_label]
    host_default, port_default, ssl_default = preset if preset else (smtp.host, smtp.port, smtp.use_ssl)

    with st.form("smtp_form"):
        host = st.text_input("SMTP 服务器", value=host_default, help="如 smtp.qq.com、smtp.163.com")
        col_port, col_ssl = st.columns(2)
        port = col_port.number_input("端口", value=int(port_default), min_value=1, max_value=65535, step=1)
        use_ssl = col_ssl.checkbox("使用 SSL", value=ssl_default, help="465 端口勾选；587 端口走 STARTTLS 则不勾")
        username = st.text_input("登录用户名", value=smtp.username, help="通常就是邮箱地址")
        password = st.text_input("密码 / 授权码", value=smtp.password, type="password")
        sender = st.text_input("发件地址", value=smtp.sender, help="留空则用登录用户名")
        recipients = st.text_input(
            "默认收件地址",
            value=", ".join(smtp.recipients),
            help="多个地址用英文逗号分隔。任务自己填了收件地址就以任务为准，这里是兜底",
        )
        saved = st.form_submit_button("保存", type="primary")

    if saved:
        store.save_smtp(
            SmtpConfig(
                host=host.strip(),
                port=int(port),
                use_ssl=use_ssl,
                username=username.strip(),
                password=password,
                sender=sender.strip(),
                recipients=parse_recipients(recipients),
            )
        )
        st.session_state["flash"] = "SMTP 配置已保存"
        st.rerun()

    st.divider()
    st.subheader("发送测试邮件")
    st.caption("会带一张小图，用来验证内嵌图片（cid）这条链路 —— 邮件里最容易出问题的就是它。")
    test_to = st.text_input("测试收件地址", value=", ".join(smtp.recipients), help="留空则用上面配置的默认收件地址")
    if st.button("发送测试邮件"):
        target = SmtpConfig(**{**smtp.model_dump(), "recipients": parse_recipients(test_to) or smtp.recipients})
        if not target.is_ready:
            st.error("SMTP 未配置完整：服务器、发件人、收件人都要有")
            return
        with st.spinner("正在发送…"):
            try:
                notify.send_mail(
                    target,
                    subject="[股票监控] 测试邮件",
                    html_body=(
                        '<html><body style="font-family:sans-serif;">'
                        "<h3>测试邮件</h3>"
                        f"<p>发送时间 {datetime.now():%Y-%m-%d %H:%M:%S}</p>"
                        '<img src="cid:signal-chart.png" style="max-width:100%;"/>'
                        "</body></html>"
                    ),
                    image=render_test_chart(),
                )
            except Exception as e:
                st.error(f"发送失败：{type(e).__name__}: {e}")
            else:
                st.success("测试邮件已发送，去收件箱看看图片是否正常显示")


def render_runs_tab() -> None:
    """执行历史"""
    jobs = store.list_jobs()
    options = ["全部"] + [j.name for j in jobs]
    picked = st.selectbox("按任务筛选", options, key="runs_filter")
    job_id = next((j.id for j in jobs if j.name == picked), None)

    runs = store.list_runs(limit=200, job_id=job_id)
    if not runs:
        st.info("还没有执行记录。")
        return

    st.dataframe(
        pd.DataFrame(
            [
                {
                    "开始": r.started_at,
                    "任务": r.job_name,
                    "状态": "成功" if r.status == "ok" else "失败",
                    "信号": signal_label(r.signal),
                    "信号日": r.bar_date or "-",
                    "信号价": r.price,
                    "已发邮件": "是" if r.notified else "否",
                    "说明": r.message,
                }
                for r in runs
            ]
        ),
        use_container_width=True,
        hide_index=True,
    )
    st.caption(
        "同一个（任务, 信号, 信号日）只会发一次邮件：容器重启补跑、或重复点「立即运行」撞上同一个信号时会被跳过。"
    )


def main() -> None:
    st.title("定时监控")
    st.caption(
        "到点拉一次行情，用整段历史跑一遍定参回测，看最后一根 bar 上策略会不会动手 —— "
        "是买卖点就发邮件，附图、指标依据和历史买卖点。"
    )

    if flash := st.session_state.pop("flash", None):
        st.success(flash)

    tab_tasks, tab_smtp, tab_runs = st.tabs(["任务", "邮件设置", "执行历史"])

    with tab_tasks:
        st.subheader("任务列表")
        render_job_list()
        st.divider()
        render_job_actions()
        st.divider()

        nonce = st.session_state.setdefault("job_form_nonce", 0)
        editing_id = st.session_state.get("editing_job_id")
        if editing_id is not None:
            editing_job = store.get_job(editing_id)
            if editing_job is None:
                st.session_state.pop("editing_job_id", None)
                st.rerun()
            st.subheader(f"编辑任务：{editing_job.name}")
            render_job_form(editing_job, nonce)
            if st.button("取消编辑"):
                st.session_state.pop("editing_job_id", None)
                st.rerun()
        else:
            st.subheader("新建任务")
            render_job_form(None, nonce)

    with tab_smtp:
        render_smtp_tab()

    with tab_runs:
        render_runs_tab()


main()
