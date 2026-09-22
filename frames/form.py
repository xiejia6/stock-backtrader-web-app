import streamlit as st

from utils.labels import display_name


def params_selector_ui(params: dict) -> tuple[bool, dict]:
    params_parse = dict()
    with st.form("params"):
        for param in params:
            if param["type"] == "int":
                # 标签用中文展示名，但 params_parse 的键必须仍是 param["name"]：
                # 它一路传到 cerebro.optstrategy，得是 backtrader 的参数名
                label = display_name(param["name"])
                col1, col2 = st.columns(2)
                with col1:
                    min_number = st.number_input("最小 " + label, value=param["min"])
                with col2:
                    max_number = st.number_input("最大 " + label, value=param["max"])
                params_parse[param["name"]] = range(min_number, max_number, param["step"])
            else:
                pass
        submitted = st.form_submit_button("开始回测", type="primary")
    return submitted, params_parse
