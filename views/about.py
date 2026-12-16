import streamlit as st

from core.site import site

SITE = site()

st.title("About us")

st.header("Our story")
st.write(
    "Tell visitors how the farm started, who runs it, and why you do this work. "
    "Two or three short paragraphs is plenty."
)

st.header("What we grow")
left, middle, right = st.columns(3)
left.markdown("**Vegetables**\n\nSeasonal produce, picked close to when it's sold.")
middle.markdown("**Eggs**\n\nFrom hens that spend their days outside.")
right.markdown("**Beef and hay**\n\nRaised and cut on our own ground.")

st.header("How we farm")
st.write("Describe your practices: soil care, animal care, anything you want customers to know.")

st.header("Get in touch")
st.write(f"**{SITE['name']}**  \n{SITE['location']}  \n{SITE['email']}  \n{SITE['phone']}")
