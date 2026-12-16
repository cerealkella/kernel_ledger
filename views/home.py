import streamlit as st

from core.blog import load_posts
from core.site import site

SITE = site()

st.title(SITE["name"])
st.subheader(SITE["tagline"])

st.write(
    "Welcome. We're a small family farm. Here you'll find what we're growing, "
    "how we work, and notes from the field. Write a sentence or two here about "
    "what makes your farm yours."
)

posts = load_posts()[:3]
if posts:
    st.header("Latest from the blog")
    for post in posts:
        with st.container(border=True):
            st.markdown(f"**{post.title}**")
            st.caption(f"{post.date:%B %d, %Y}")
            if post.summary:
                st.write(post.summary)
            if st.button("Read post", key=f"home-{post.slug}"):
                st.session_state["_open_post"] = post.slug
                st.switch_page("views/blog.py")

st.divider()
st.caption(f"{SITE['location']}  |  {SITE['email']}  |  {SITE['phone']}")
