from __future__ import annotations

import logging
from datetime import date, datetime

import pandas as pd
import streamlit as st

import reports
from core import auth, pdf_export
from reports.base import ChartSpec, Param, Report, chart_frame
from core.site import APP_NAME, site
from core.formatting import money_columns
from core.sparkline import NEG, POS, drop_series_columns, series_columns, svg_bars

auth.require_login()
reports.load_all()
user = auth.current_user()
catalog = reports.all_reports(role=user.get("role", "staff"))   # staff never even see owner-only reports
audit = logging.getLogger("audit")

ss = st.session_state
ss.setdefault("run_results", {})   # report id -> record of its latest run


# ------------------------------------------------------------------ helpers
def slug(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")


def render_param(report: Report, p: Param):
    key = f"param:{report.id}:{p.key}"
    default = p.default() if callable(p.default) else p.default
    help_text = p.help or None

    if p.kind == "date_range":
        default = default or (date(date.today().year, 1, 1), date.today())
        return st.date_input(p.label, value=default, key=key, help=help_text)
    options = p.options() if callable(p.options) else p.options
    if p.kind == "select":
        index = list(options).index(default) if default in options else 0
        return st.selectbox(p.label, options, index=index, key=key, help=help_text)
    if p.kind == "multiselect":
        return st.multiselect(p.label, options, default=default if default is not None else list(options),
                              key=key, help=help_text)
    if p.kind == "number":
        return st.number_input(p.label, value=default or 0, key=key, help=help_text)
    if p.kind == "checkbox":
        return st.checkbox(p.label, value=bool(default), key=key, help=help_text)
    return st.text_input(p.label, value=default or "", key=key, help=help_text)


def params_are_valid(report: Report, values: dict) -> str | None:
    for p in report.params:
        v = values[p.key]
        if p.kind == "date_range" and (not isinstance(v, tuple) or len(v) != 2):
            return f"Pick both a start and end date for {p.label.lower()}."
        if p.kind == "multiselect" and not v:
            return f"Choose at least one option for {p.label.lower()}."
    return None


def to_section(report: Report, values: dict, result, ran_at: datetime) -> pdf_export.Section:
    labels = {p.key: p.label for p in report.params}
    return pdf_export.Section(
        title=report.title, description=report.description,
        params={labels[k]: v for k, v in values.items()}, generated_at=ran_at,
        metrics=result.metrics, tables=result.tables, notes=result.notes,
        money_columns=result.money_columns, line_charts=result.line_charts,
        chart_specs=result.chart_specs(),
    )


def run_report(report: Report, values: dict) -> None:
    if report.roles and user.get("role") not in report.roles:
        st.error("You don't have access to this report.")
        return
    ran_at = datetime.now()
    audit.info("user=%s report=%s params=%s", user["username"], report.id, values)
    try:
        with st.spinner(f"Running {report.title}..."):
            result = report.run(**values)
            section = to_section(report, values, result, ran_at)
            sections = result.pdf_sections or [section]       # a report may bring its own PDF layout
            pdf = pdf_export.build_pdf(sections, business=site()["name"], title=result.pdf_title)
    except Exception as exc:  # show the problem instead of a blank page
        st.error(f"{report.title} could not run: {exc}")
        with st.expander("Technical details"):
            st.exception(exc)
        return
    ss.run_results[report.id] = {"report": report, "section": section, "sections": sections, "result": result,
                                 "pdf": pdf, "ran_at": ran_at}


def sections_for_pdf(rec: dict) -> list:
    """The report's PDF sections without the tables the person chose to leave out."""
    leave_out = rec.get("leave_out", ())
    return [pdf_export.without_tables(sec, leave_out) for sec in rec["sections"]] if leave_out else rec["sections"]


def pdf_for(rec: dict) -> bytes:
    """The report's PDF, rebuilt (once per choice) when tables are left out."""
    leave_out = tuple(sorted(rec.get("leave_out", ())))
    if not leave_out:
        return rec["pdf"]
    cache = rec.setdefault("pdf_by_choice", {})
    if leave_out not in cache:
        cache[leave_out] = pdf_export.build_pdf(sections_for_pdf(rec), business=site()["name"], title=rec["result"].pdf_title)
    return cache[leave_out]


def draw_chart(spec: ChartSpec, tables: dict) -> None:
    df = chart_frame(spec, tables)
    if df is None:
        return
    if spec.title:
        st.markdown(f"**{spec.title}**")
    draw = {"bar": st.bar_chart, "line": st.line_chart, "area": st.area_chart}.get(spec.kind, st.bar_chart)
    draw(df, x=spec.x, y=spec.y)


def show_record(rec: dict) -> None:
    report: Report = rec["report"]
    result = rec["result"]
    section = rec["section"]

    options = "; ".join(f"{k}: {pdf_export.format_param(v)}" for k, v in section.params.items())
    st.caption(f"Run {rec['ran_at']:%b %d, %Y %I:%M %p}" + (f"  |  {options}" if options else ""))

    names = list(result.tables)
    rec["leave_out"] = ()
    if len(names) > 1 and not result.pdf_sections:            # a report with its own PDF layout is left as it is
        keep = st.multiselect("Tables in the PDF", names, default=names, key=f"pdftables:{report.id}:{rec['ran_at']:%H%M%S%f}",
                              help="Take a table out to leave it, and any chart drawn from it, out of the PDF. "
                                   "Everything stays on this page. The report pack uses the same choice.")
        rec["leave_out"] = tuple(n for n in names if n not in keep)
    buttons = st.columns([1, 1, 2] if result.attachments else [1, 3])
    buttons[0].download_button("Download PDF", pdf_for(rec), file_name=f"{slug(report.title)}-{rec['ran_at']:%Y%m%d}.pdf",
                               mime="application/pdf", type="primary", icon=":material/picture_as_pdf:",
                               key=f"pdf:{report.id}")
    for i, extra in enumerate(result.attachments):
        buttons[1 + i].download_button(extra.label, extra.data, file_name=extra.filename, mime=extra.mime,
                                       icon=":material/folder_zip:", key=f"extra:{report.id}:{i}")

    if result.metrics:
        cols = st.columns(min(4, len(result.metrics)))
        for i, (label, value) in enumerate(result.metrics.items()):
            cols[i % len(cols)].metric(label, value if isinstance(value, str) else pdf_export.format_value(value))

    for spec in result.chart_specs():
        draw_chart(spec, result.tables)
    for line in result.line_charts:
        st.markdown(f"**{line.title}**")
        st.line_chart(line.data, x=line.x, y=line.y, color=line.series)

    def column_settings(df: pd.DataFrame) -> dict:
        dollars = set(money_columns(df, result.money_columns))
        bars = series_columns(df)
        config = {}
        for col in df.columns:
            if col in bars:
                config[col] = st.column_config.ImageColumn(
                    help="One bar per year, oldest first, the chosen year last. Green above the line is income, "
                         "red below it is expense. Each row is scaled to its own largest year; hover a bar for its amount.",
                    width=112)
            elif str(col) in dollars:
                config[col] = st.column_config.NumberColumn(format="dollar")      # $1,234.50
            elif pd.api.types.is_float_dtype(df[col]):
                config[col] = st.column_config.NumberColumn(format="%.2f")
        return config

    def show_drill(view) -> None:
        with st.container(border=True):
            st.subheader(view.title)
            if view.trend is not None and len(view.trend):
                chart = pd.DataFrame({"year": view.trend["year"].astype(str),
                                      "Income": view.trend["amount"].clip(lower=0),
                                      "Expense": view.trend["amount"].clip(upper=0)})
                st.markdown(f"**{view.trend_title or 'By year'}**")
                st.bar_chart(chart, x="year", y=["Income", "Expense"], color=[POS, NEG], stack=True)     # green above the line, red below
            for tname, tdf in view.tables.items():
                st.markdown(f"**{tname}**")
                st.dataframe(tdf, width="stretch", hide_index=True, column_config={
                    c: st.column_config.NumberColumn(format="dollar") for c in tdf.columns if c == "Amount"})
                st.download_button("Download CSV", tdf.to_csv(index=False, float_format="%.2f").encode(),
                                   file_name=f"{slug(view.title)}-{slug(tname)}.csv", mime="text/csv",
                                   key=f"drill:{report.id}:{tname}", icon=":material/download:")

    def show_table(name: str) -> None:
        df = result.tables[name]
        drill = result.drilldown if result.drilldown and result.drilldown.table == name else None
        shown = df.copy()
        for col in series_columns(shown):          # drawn as small images, scaled to each row's own largest year
            shown[col] = shown[col].map(svg_bars)
        kwargs = {}
        if drill:
            st.caption(drill.hint)
            kwargs = {"on_select": "rerun", "selection_mode": "single-row", "key": f"sel:{report.id}:{name}"}
        event = st.dataframe(shown, width="stretch", hide_index=True, column_config=column_settings(df), **kwargs)
        if drill:
            rows = event.selection.rows if event is not None else []
            if rows and rows[0] < len(df):
                row = {k: (v.item() if hasattr(v, "item") else v) for k, v in df.iloc[rows[0]].to_dict().items()}
                view = drill.view(row)
                if view:
                    show_drill(view)
        out = drop_series_columns(df)
        st.download_button("Download CSV", out.to_csv(index=False, float_format="%.2f").encode(), file_name=f"{slug(report.title)}-{slug(name)}.csv",
                           mime="text/csv", key=f"csv:{report.id}:{name}", icon=":material/download:")

    if len(names) == 1:
        show_table(names[0])
    else:
        for tab, name in zip(st.tabs(names), names):
            with tab:
                show_table(name)

    if result.notes:
        st.info(result.notes)


# --------------------------------------------------------------------- page
st.title(APP_NAME)
st.caption("Financial reports from your GnuCash books")

try:
    from ledger import runtime
    if runtime.configured():
        _books = runtime.business()
        saved = datetime.fromtimestamp(_books.db.version() / 1e9)
        st.caption(f"Books last saved {saved:%b %d, %Y %I:%M %p}. Reports refresh automatically when the book changes.")
        if holders := _books.locked_by():
            st.warning("GnuCash currently has the book open, so recent edits may not be saved yet.")
except Exception:
    st.error("The books could not be opened. Check the configured path and permissions.")
    st.stop()

if not catalog:
    st.info("No reports are registered yet. Add a function decorated with `@register` in the `reports/` folder.")
    st.stop()

run_tab, pack_tab = st.tabs(["Run a report", "Export a report pack"])

with run_tab:
    picker, output = st.columns([1, 3], gap="large")

    with picker:
        categories = ["All"] + sorted({r.category for r in catalog.values()})
        category = st.selectbox("Category", categories)
        choices = [r.id for r in catalog.values() if category in ("All", r.category)]
        report: Report = catalog[st.selectbox("Report", choices, format_func=lambda rid: catalog[rid].title)]

        if report.description:
            st.caption(report.description)

        values = {p.key: render_param(report, p) for p in report.params}
        problem = params_are_valid(report, values)
        if problem:
            st.warning(problem)
        if st.button("Run report", type="primary", disabled=bool(problem), icon=":material/play_arrow:"):
            run_report(report, values)

    with output:
        record = ss.run_results.get(report.id)
        if record:
            show_record(record)
        else:
            st.info("Choose your options and select **Run report**. Results appear here.")

with pack_tab:
    done = ss.run_results
    if not done:
        st.info("Run one or more reports first. They'll be listed here so you can combine them into a single PDF.")
    else:
        selected = st.multiselect(
            "Reports to include", list(done), default=list(done),
            format_func=lambda rid: f"{done[rid]['report'].title} (run {done[rid]['ran_at']:%I:%M %p})",
        )
        title = st.text_input("Pack title", value="Financial report pack")

        signature = (tuple(selected), title, tuple(done[r]["ran_at"] for r in selected), tuple(done[r].get("leave_out", ()) for r in selected))
        if st.button("Build PDF", disabled=not selected, type="primary", icon=":material/picture_as_pdf:"):
            try:
                pdf = pdf_export.build_pdf([sec for r in selected for sec in sections_for_pdf(done[r])],
                                           business=site()["name"], title=title)
                ss["pack"] = {"signature": signature, "pdf": pdf}
            except Exception as exc:
                st.error(f"The PDF could not be built: {exc}")

        pack = ss.get("pack")
        if pack and pack["signature"] == signature:
            st.download_button("Download report pack", pack["pdf"], file_name=f"{slug(title)}-{date.today():%Y%m%d}.pdf",
                               mime="application/pdf", icon=":material/download:")

        st.divider()
        if st.button("Clear results"):
            ss.run_results = {}
            ss.pop("pack", None)
            st.rerun()
