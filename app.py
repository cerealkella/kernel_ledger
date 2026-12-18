import logging

import streamlit as st

from core import auth
from core.site import APP_NAME, site

_audit = logging.getLogger("audit")      # who ran which report (never the data itself)
if not _audit.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s AUDIT %(message)s"))
    _audit.addHandler(_handler)
    _audit.setLevel(logging.INFO)
    _audit.propagate = False

st.set_page_config(page_title=site()["name"], page_icon=":material/agriculture:", layout="wide")

public_pages = [
    st.Page("views/home.py", title="Home", icon=":material/home:", default=True),
    st.Page("views/about.py", title="About us", icon=":material/info:"),
    st.Page("views/blog.py", title="Blog", icon=":material/article:", url_path="blog"),
]

dashboard_page = None
if auth.current_user():
    dashboard_page = st.Page("views/dashboard.py", title="Reports", icon=":material/monitoring:", url_path="reports")
    private = [dashboard_page]
    if auth.current_user().get("role") == "owner":
        private.append(st.Page("views/depreciation.py", title="Depreciation", icon=":material/calculate:", url_path="depreciation"))
    pages = {"": public_pages, APP_NAME: private}
else:
    pages = {"": public_pages, APP_NAME: [st.Page("views/login.py", title="Sign in", icon=":material/lock:", url_path="sign-in")]}

nav = st.navigation(pages)

if dashboard_page and st.session_state.pop("just_logged_in", False):
    st.switch_page(dashboard_page)

if user := auth.current_user():
    st.sidebar.divider()
    st.sidebar.caption(f"Signed in as {user['name']}")
    st.sidebar.button("Sign out", on_click=auth.logout, icon=":material/logout:")

nav.run()
