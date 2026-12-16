"""Blog posts are Markdown files in content/posts/ with a small header:

    ---
    title: Spring planting update
    date: 2026-04-12
    summary: One sentence shown in the post list.
    image: images/seedlings.jpg      (optional, relative to content/)
    draft: true                      (optional, hides the post)
    ---
    Post body in Markdown...
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import streamlit as st

CONTENT_DIR = Path(__file__).resolve().parent.parent / "content"
POSTS_DIR = CONTENT_DIR / "posts"


@dataclass(frozen=True)
class Post:
    slug: str
    title: str
    date: date
    summary: str
    body: str
    image: str | None = None


def parse_post(path: Path) -> Post | None:
    text = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            for line in parts[1].strip().splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    meta[key.strip().lower()] = value.strip().strip("\"'")
            body = parts[2].strip()

    if meta.get("draft", "").lower() in {"true", "yes", "1"}:
        return None

    try:
        post_date = date.fromisoformat(meta.get("date") or path.stem[:10])
    except ValueError:
        post_date = date.fromtimestamp(path.stat().st_mtime)

    return Post(
        slug=path.stem,
        title=meta.get("title", path.stem.replace("-", " ").title()),
        date=post_date,
        summary=meta.get("summary", ""),
        body=body,
        image=meta.get("image"),
    )


@st.cache_data(ttl=300, show_spinner=False)
def load_posts() -> list[Post]:
    posts = [parse_post(p) for p in sorted(POSTS_DIR.glob("*.md"))]
    return sorted((p for p in posts if p), key=lambda p: p.date, reverse=True)
