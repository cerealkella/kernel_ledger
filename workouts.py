"""Workout explorer: streamlit run workouts.py  (add `-- --test` for test data)"""
import sqlite3
import sys
from datetime import date, datetime, timedelta

import pandas as pd
import plotly.express as px
import streamlit as st

import sync_joplin

COLORS = {"Push-ups": "#E4572E", "Pull-ups": "#2E86AB", "Chin-ups": "#8E5EA2",
          "Squats": "#3BB273", "Sit-ups": "#E1A100"}
CUTOFF = date(2024, 3, 10)  # earlier push-up notes are daily totals
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

st.set_page_config(page_title="Rep Log", page_icon="💪", layout="wide")
st.markdown("""<style>
@import url('https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@600;800&display=swap');
h1, h2, h3, [data-testid="stMetricValue"] {font-family:'Barlow Condensed',sans-serif !important;}
h1 {font-size:4rem !important;}
</style>""", unsafe_allow_html=True)

st.title("Rep log 💪")
if "toast" in st.session_state:
    st.toast(st.session_state.pop("toast"))

DB = sync_joplin.TEST_DB if "--test" in sys.argv else sync_joplin.DB
if DB == sync_joplin.TEST_DB:
    st.warning("Showing TEST data.")
if not DB.exists():
    st.info("No data yet. Run `python sync_joplin.py` first.")
    st.stop()

con = sqlite3.connect(DB)
# Fixes live in their own table, so imports never overwrite them
con.execute("CREATE TABLE IF NOT EXISTS corrections (note_id TEXT PRIMARY KEY, reps INTEGER NOT NULL)")
df = pd.read_sql("""SELECT s.note_id, s.exercise, COALESCE(c.reps, s.reps) AS reps, s.body,
    s.user_created_time, s.latitude, s.longitude, c.reps IS NOT NULL AS fixed
    FROM sets s LEFT JOIN corrections c USING (note_id)""", con)
con.execute(sync_joplin.WEIGHTS_TABLE)
weights = pd.read_sql("""SELECT w.note_id, COALESCE(c.reps, w.weight) AS weight, w.body,
    w.user_created_time FROM weights w LEFT JOIN corrections c USING (note_id)
    ORDER BY w.user_created_time""", con)
weights["when"] = pd.to_datetime([datetime.fromtimestamp(ms / 1000) for ms in weights.user_created_time])
con.close()
all_sets = df
df = df.dropna(subset=["reps"])
if df.empty:
    st.info("No sets with rep counts yet. Put a number in each note body, then sync.")
    st.stop()

# Local time of the computer running this app
df["when"] = pd.to_datetime([datetime.fromtimestamp(ms / 1000) for ms in df.user_created_time])
df["day"] = df.when.dt.date
df["reps"] = df.reps.astype(int)

# Split old push-up daily totals into estimated sets (the database is unchanged)
old = (df.exercise == "Push-ups") & (df.day < CUTOFF)
typical = df.loc[(df.exercise == "Push-ups") & ~old, "reps"].median()
size = st.sidebar.number_input("Set size for old push-up totals", 1, 200,
                               max(1, round(typical)) if pd.notna(typical) else 20)
df["estimated"] = old
parts = []
for total, is_old in zip(df.reps, old):
    n = max(1, min(total, int(total / size + 0.5))) if is_old else 1
    q, r = divmod(total, n)
    parts.append([q + 1] * r + [q] * (n - r))
df["reps"] = parts
df = df.explode("reps", ignore_index=True)
df["reps"] = df.reps.astype(int)

picked = st.sidebar.multiselect("Exercises", sorted(df.exercise.unique()),
                                default=sorted(df.exercise.unique()))
start, end = min([df.day.min(), *weights.when.dt.date]), date.today()
chosen = st.sidebar.date_input("Dates", (start, end))
if len(chosen) == 2:
    start, end = chosen
view = df[df.exercise.isin(picked) & df.day.between(start, end)]
if view.empty:
    st.warning("Nothing matches those filters.")
    st.stop()

# Streaks follow the selected exercises, but not the date range
days = sorted(set(df[df.exercise.isin(picked)].day))
best = run = 0
prev = None
for d in days:
    run = run + 1 if prev and d - prev == timedelta(days=1) else 1
    best, prev = max(best, run), d
current = run if date.today() - prev <= timedelta(days=1) else 0

for col, (label, value) in zip(st.columns(5), [
        ("Total reps", f"{view.reps.sum():,}"), ("Sets", f"{len(view):,}"),
        ("Workout days", view.day.nunique()),
        ("Current streak", f"{current} 🔥" if current else "0"),
        ("Longest streak", best)]):
    col.metric(label, value)

# Calendar of the last year
st.subheader("The year in chalk")
today = date.today()
first = today - timedelta(days=today.weekday() + 52 * 7)
daily = view.groupby("day").reps.sum()
grid = [[None] * 53 for _ in range(7)]
labels = [[""] * 53 for _ in range(7)]
for i in range((today - first).days + 1):
    d = first + timedelta(days=i)
    grid[d.weekday()][i // 7] = int(daily.get(d, 0))
    labels[d.weekday()][i // 7] = f"{d:%b %d, %Y}"
fig = px.imshow(grid, y=DAYS, x=[first + timedelta(weeks=w) for w in range(53)],
                color_continuous_scale=["rgba(128,128,128,0.15)", "#F4A261", "#E4572E", "#8B1E0F"],
                aspect="auto")
fig.update_traces(customdata=labels, xgap=3, ygap=3,
                  hovertemplate="%{customdata}: %{z} reps<extra></extra>")
fig.update_layout(height=230, margin=dict(l=0, r=0, t=10, b=0), coloraxis_showscale=False)
st.plotly_chart(fig)

tabs = st.tabs(["Progress", "Records", "Habits", "Places", "Outliers", "Delete", "Weight"])

with tabs[0]:
    per_day = (view.assign(real=view.reps.where(~view.estimated))
               .groupby(["day", "exercise"], as_index=False)
               .agg(sum=("reps", "sum"), max=("real", "max")))
    st.plotly_chart(px.bar(per_day, x="day", y="sum", color="exercise",
                           color_discrete_map=COLORS, title="Reps per day"))
    st.plotly_chart(px.line(per_day, x="day", y="max", color="exercise", markers=True,
                            color_discrete_map=COLORS, title="Biggest set each day"))
    per_day["total"] = per_day.groupby("exercise")["sum"].cumsum()
    st.plotly_chart(px.line(per_day, x="day", y="total", color="exercise",
                            color_discrete_map=COLORS, title="Running total"))

with tabs[1]:
    for name, g in view.groupby("exercise"):
        real = g[~g.estimated]  # estimated sets can't be records
        top = real.loc[real.reps.idxmax()] if len(real) else None
        total = int(g.reps.sum())
        goal = next((m for m in (100, 500, 1000, 2500, 5000, 10000, 25000, 50000)
                     if m > total), (total // 50000 + 1) * 50000)
        st.subheader(name if top is None else f"{name}: best set {top.reps}")
        if top is not None:
            st.caption(f"Set on {top.when:%b %d, %Y}")
        st.progress(total / goal, text=f"{total:,} of {goal:,} lifetime milestone (in selected dates)")

with tabs[2]:
    habit = view.assign(weekday=view.when.dt.day_of_week.map(dict(enumerate(DAYS))),
                        hour=view.when.dt.hour)
    st.plotly_chart(px.density_heatmap(
        habit, x="hour", y="weekday", z="reps", histfunc="sum",
        category_orders={"weekday": DAYS}, range_x=[-0.5, 23.5], nbinsx=24,
        color_continuous_scale="Oranges", title="When you train"))
    st.dataframe(view.sort_values("when", ascending=False)[["when", "exercise", "reps", "estimated", "body"]],
                 hide_index=True)

with tabs[3]:
    places = view.dropna(subset=["latitude", "longitude"])
    if places.empty:
        st.info("No location data in these sets. Check that geolocation is enabled in Joplin.")
    else:
        spots = (places.assign(latitude=places.latitude.round(4), longitude=places.longitude.round(4))
                 .groupby(["latitude", "longitude"], as_index=False).reps.sum())
        spots["size"] = 30 + spots.reps ** 0.5 * 5  # metres
        st.map(spots, size="size", color="#E4572E")

with tabs[4]:
    st.caption("Original entries (all dates) compared with the median for that exercise. "
               "Old push-up daily totals are compared only with each other.")
    low, high = st.slider("Flag below / above this multiple of the median",
                          0.0, 5.0, (0.5, 2.0), 0.1)
    raw = all_sets[all_sets.exercise.isin(picked)].copy()
    raw["when"] = pd.to_datetime([datetime.fromtimestamp(ms / 1000) for ms in raw.user_created_time])
    is_total = (raw.exercise == "Push-ups") & (raw.when.dt.date < CUTOFF)
    raw["type"] = is_total.map({True: "daily total", False: "set"})
    raw["median"] = raw.groupby(["exercise", "type"]).reps.transform("median")
    raw["x median"] = (raw.reps / raw["median"]).round(2)
    unclear = ~raw.body.map(sync_joplin.is_clean)
    outside = (raw["x median"] < low) | (raw["x median"] > high)
    flagged = raw[~raw.fixed.astype(bool) & (unclear | outside)]
    if flagged.empty:
        st.success("Nothing looks off.")
    else:
        flagged = flagged.sort_values("when", ascending=False).copy()
        state = st.session_state
        state.setdefault("suggest", False)
        state.setdefault("version", 0)
        if st.button("Suggest fixes (median)"):
            state["suggest"] = True
            state["version"] += 1
        flagged["new reps"] = pd.array([pd.NA] * len(flagged), dtype="Int64")
        if state["suggest"]:
            need = ((flagged["x median"] < low) | (flagged["x median"] > high)
                    | flagged.reps.isna()) & flagged["median"].notna() & (flagged["type"] != "daily total")
            flagged.loc[need, "new reps"] = flagged.loc[need, "median"].round().astype("Int64")
        st.caption("Fill in **new reps**, then save. To keep a genuine value, enter it unchanged. "
                   "Blank rows are left alone. Daily totals get no suggestions.")
        cols = ["when", "exercise", "type", "body", "reps", "median", "new reps"]
        edited = st.data_editor(
            flagged[cols], hide_index=True, key=f"fix-{state['version']}",
            disabled=cols[:-1],
            column_config={"new reps": st.column_config.NumberColumn(min_value=0, step=1)})
        if st.button("Save fixes", type="primary"):
            changes = [(flagged.at[idx, "note_id"], int(v))
                       for idx, v in edited["new reps"].items() if pd.notna(v)]
            if changes:
                con = sqlite3.connect(DB)
                with con:
                    con.executemany("INSERT OR REPLACE INTO corrections VALUES (?, ?)", changes)
                con.close()
                state["suggest"] = False
                state["version"] += 1
                state["toast"] = f"Saved {len(changes)} entries"
                st.rerun()
            else:
                st.info("Nothing to save yet.")

    done = all_sets[all_sets.fixed.astype(bool)]
    if len(done):
        with st.expander(f"Fixed or confirmed entries ({len(done)})"):
            names = {r.note_id: f"{datetime.fromtimestamp(r.user_created_time / 1000):%b %d, %Y %H:%M}, "
                                f"{r.exercise}: {int(r.reps)} (was {(r.body or '').strip()[:20]})"
                     for r in done.itertuples()}
            undo = st.multiselect("Entries to restore", list(names), format_func=names.get)
            if st.button("Undo selected", disabled=not undo):
                con = sqlite3.connect(DB)
                with con:
                    con.executemany("DELETE FROM corrections WHERE note_id = ?", [(n,) for n in undo])
                con.close()
                st.rerun()

with tabs[5]:
    st.caption("Removes an entry from this database only. There is no undo here.")
    notes = {
        r.note_id: f"{datetime.fromtimestamp(r.user_created_time / 1000):%b %d, %Y %H:%M}, "
                   f"{r.exercise}: {(r.body or '').strip()[:40]}"
        for r in all_sets.sort_values("user_created_time", ascending=False).itertuples()
    }
    note_id = st.selectbox("Entry", list(notes), format_func=notes.get,
                           index=None, placeholder="Choose an entry")
    if note_id:
        sure = st.checkbox("Yes, delete this entry", key=f"sure-{note_id}")
        if st.button("Delete entry", type="primary", disabled=not sure):
            con = sqlite3.connect(DB)
            with con:
                con.execute("DELETE FROM sets WHERE note_id = ?", (note_id,))
            con.close()
            st.session_state["toast"] = "Entry deleted"
            st.rerun()

with tabs[6]:
    w = weights[weights.when.dt.date.between(start, end)].dropna(subset=["weight"])
    if w.empty:
        st.info("No weigh-ins in these dates. Run the sync to import them.")
    else:
        daily_w = w.set_index("when").weight.resample("D").mean()
        trend = pd.DataFrame({"weigh-in": daily_w,
                              "7-day average": daily_w.rolling(7, min_periods=1).mean()}).dropna(subset=["weigh-in"])
        a, b = st.columns(2)
        a.metric("Latest (lb)", f"{w.weight.iloc[-1]:.1f}")
        b.metric("Change over these dates (lb)", f"{w.weight.iloc[-1] - w.weight.iloc[0]:+.1f}")
        st.plotly_chart(px.line(trend, markers=True, labels={"value": "lb", "when": "", "variable": ""}))
        st.caption("Fix typos in the weight column, then save.")
        table = w.iloc[::-1][["when", "body", "weight"]]
        edited_w = st.data_editor(table, hide_index=True, disabled=["when", "body"], key="weights")
        if st.button("Save weights"):
            changed = edited_w.weight.notna() & (edited_w.weight != table.weight)
            con = sqlite3.connect(DB)
            with con:
                con.executemany("INSERT OR REPLACE INTO corrections VALUES (?, ?)",
                                [(w.at[i, "note_id"], float(edited_w.at[i, "weight"]))
                                 for i in edited_w.index[changed]])
            con.close()
            st.rerun()
