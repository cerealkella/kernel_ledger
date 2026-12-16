import streamlit as st

from core.blog import CONTENT_DIR, load_posts

ss = st.session_state
if pending := ss.pop("_open_post", None):
    st.query_params["post"] = pending

posts = {p.slug: p for p in load_posts()}
slug = st.query_params.get("post")

if slug in posts:
    post = posts[slug]
    if st.button("Back to all posts", icon=":material/arrow_back:"):
        st.query_params.clear()
        st.rerun()
    st.title(post.title)
    st.caption(f"{post.date:%B %d, %Y}")
    if post.image and (CONTENT_DIR / post.image).exists():
        st.image(str(CONTENT_DIR / post.image))
    st.markdown(post.body)
else:
    st.title("Blog")
    if not posts:
        st.info("No posts yet. Add a Markdown file to `content/posts/` and it will appear here.")
    for post in posts.values():
        with st.container(border=True):
            st.subheader(post.title)
            st.caption(f"{post.date:%B %d, %Y}")
            if post.summary:
                st.write(post.summary)
            if st.button("Read post", key=f"read-{post.slug}"):
                st.query_params["post"] = post.slug
                st.rerun()
