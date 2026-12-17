import streamlit as st

from core import auth
from core.site import APP_NAME, APP_TAGLINE

st.title(f"{APP_NAME} sign in")
st.caption(f"{APP_TAGLINE}. For owners and staff; public visitors can read the blog without signing in.")

if not auth.users_configured():
    st.warning("No users are set up yet. Add a `[users.<name>]` entry to `.streamlit/secrets.toml` "
               "(see `secrets.toml.example`).")
    st.stop()

with st.form("login"):
    username = st.text_input("Username")
    password = st.text_input("Password", type="password")
    submitted = st.form_submit_button("Sign in", type="primary")

if submitted:
    ok, message = auth.attempt_login(username, password)
    if ok:
        st.rerun()
    else:
        st.error(message)
