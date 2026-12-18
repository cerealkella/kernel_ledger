"""Report registry.

Every .py file in this folder (except base.py and files starting with "_")
is imported automatically, and any function decorated with @register shows up
in the dashboard. To add a report, drop in a new file or add a function.

    from reports import register, Param

    @register("Feed costs", category="Expenses")
    def feed_costs():
        return my_dataframe
"""
from __future__ import annotations

import importlib
import pkgutil

from .base import Attachment, ChartSpec, DrillView, Drilldown, LineChart, Param, Report, ReportResult

__all__ = ["Attachment", "DrillView", "Drilldown", "LineChart", "ChartSpec", "Param", "Report", "ReportResult", "register", "load_all", "all_reports"]

_REGISTRY: dict[str, Report] = {}


def register(title, category="General", description="", params=(), id=None, roles=()):
    def decorator(fn):
        report_id = id or fn.__name__
        _REGISTRY[report_id] = Report(
            id=report_id,
            title=title,
            category=category,
            description=description or (fn.__doc__ or "").strip(),
            fn=fn,
            params=tuple(params),
            roles=tuple(roles),
        )
        return fn

    return decorator


def load_all() -> None:
    for mod in pkgutil.iter_modules(__path__):
        if mod.name == "base" or mod.name.startswith("_"):
            continue
        importlib.import_module(f"{__name__}.{mod.name}")


def all_reports(role: str | None = None) -> dict[str, Report]:
    """All reports, or only those the given role may run."""
    items = _REGISTRY.items()
    if role is not None:
        items = [(k, r) for k, r in items if not r.roles or role in r.roles]
    return dict(sorted(items, key=lambda kv: (kv[1].category, kv[1].title)))
