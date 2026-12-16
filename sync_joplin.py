#!/usr/bin/env python3
"""Import workout notes from Joplin into SQLite, then optionally delete them.

    python sync_joplin.py                     # test run: writes workouts_test.db, deletes nothing
    python sync_joplin.py --delete --limit 1  # real import, delete just one note
    python sync_joplin.py --delete            # real import, delete all safe notes

Put the Web Clipper token in .streamlit/secrets.toml:  JOPLIN_TOKEN = "..."
"""
import argparse
import os
import re
import sqlite3
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import requests

BASE = os.getenv("JOPLIN_URL", "http://127.0.0.1:41184")
DB = Path(__file__).with_name("workouts.db")
TEST_DB = DB.with_name("workouts_test.db")
SECRETS = Path(__file__).parent / ".streamlit" / "secrets.toml"
# Titles are compared lowercased with spaces and punctuation removed,
# so "Push-ups", "pushups" and "Push up" all match.
EXERCISES = {
    "pushup": "Push-ups",
    "pullup": "Pull-ups",
    "chinup": "Chin-ups",
    "squat": "Squats",
    "situp": "Sit-ups",
    "weighin": "Weigh-in",
}
WEIGH_IN = "Weigh-in"
WEIGHTS_TABLE = """CREATE TABLE IF NOT EXISTS weights (
    note_id TEXT PRIMARY KEY, weight REAL, body TEXT, user_created_time INTEGER NOT NULL,
    created_utc TEXT NOT NULL, latitude REAL, longitude REAL)"""


def load_token():
    try:
        with SECRETS.open("rb") as f:
            return tomllib.load(f).get("JOPLIN_TOKEN")
    except (OSError, tomllib.TOMLDecodeError):
        return None


def classify(title):
    key = re.sub(r"[^a-z]", "", title.lower())
    return EXERCISES.get(key) or EXERCISES.get(key.removesuffix("s"))


def parse_reps(body):
    """First whole number in the note body, or None."""
    match = re.search(r"\d+", body or "")
    return int(match.group()) if match else None


def parse_weight(body):
    match = re.search(r"\d+(\.\d+)?", body or "")
    return float(match.group()) if match else None


def is_clean_weight(body):
    """A lone number, optionally in pounds."""
    m = re.fullmatch(r"\s*(\d+(\.\d+)?)\s*(lbs?|pounds)?\s*", body or "", re.IGNORECASE)
    return bool(m) and float(m.group(1)) > 0


def fetch_notes(token):
    page = 1
    while True:
        r = requests.get(f"{BASE}/notes", timeout=30, params={
            "token": token, "page": page, "limit": 100,
            "fields": "id,title,body,user_created_time,latitude,longitude",
        })
        if not r.ok:
            # Don't use raise_for_status(): its message includes the token.
            raise RuntimeError(f"Joplin returned HTTP {r.status_code}. Check your token.")
        data = r.json()
        yield from data["items"]
        if not data["has_more"]:
            return
        page += 1


def to_row(note, exercise):
    lat = float(note.get("latitude") or 0)
    lon = float(note.get("longitude") or 0)
    if lat == 0 and lon == 0:  # Joplin stores 0,0 when there's no location
        lat = lon = None
    ms = note["user_created_time"]
    utc = datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
    parse = parse_weight if exercise == WEIGH_IN else parse_reps
    return (note["id"], exercise, parse(note.get("body")), note.get("body"),
            ms, utc, lat, lon)


def is_clean(body):
    """Only a lone positive number (optionally 'reps') is safe to delete."""
    m = re.fullmatch(r"\s*(\d+)\s*(reps?)?\s*", body or "", re.IGNORECASE)
    return bool(m) and int(m.group(1)) > 0


def copy_db(source, target):
    src, dst = sqlite3.connect(source), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def save(rows, path):
    """Add or update rows. Never removes history."""
    con = sqlite3.connect(path)
    try:
        with con:
            con.execute("""CREATE TABLE IF NOT EXISTS sets (
                note_id TEXT PRIMARY KEY, exercise TEXT NOT NULL, reps INTEGER,
                body TEXT, user_created_time INTEGER NOT NULL,
                created_utc TEXT NOT NULL, latitude REAL, longitude REAL)""")
            con.executemany("""INSERT INTO sets VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(note_id) DO UPDATE SET
                exercise=excluded.exercise, reps=excluded.reps, body=excluded.body,
                user_created_time=excluded.user_created_time,
                created_utc=excluded.created_utc,
                latitude=excluded.latitude, longitude=excluded.longitude""",
                [r for r in rows if r[1] != WEIGH_IN])
            con.execute(WEIGHTS_TABLE)
            con.executemany("INSERT OR REPLACE INTO weights VALUES (?,?,?,?,?,?,?)",
                            [(r[0], *r[2:]) for r in rows if r[1] == WEIGH_IN])
        # Read back to confirm what is really on disk
        return dict(con.execute("SELECT note_id, body FROM sets UNION ALL "
                                "SELECT note_id, body FROM weights"))
    finally:
        con.close()


def trash_note(token, note):
    """Delete one note, unless it changed since it was imported."""
    url, params = f"{BASE}/notes/{note['id']}", {"token": token}
    now = requests.get(url, timeout=30, params={**params, "fields": "title,body"})
    if not now.ok:
        return False
    if any(now.json()[k] != note[k] for k in ("title", "body")):
        return False
    return requests.delete(url, params=params, timeout=30).ok


def run(token, delete=False, limit=None, assume_yes=False, delete_weights=False):
    matches = [(n, ex) for n in fetch_notes(token) if (ex := classify(n["title"]))]
    rows = [to_row(n, ex) for n, ex in matches]
    def clean(n, ex):
        return (is_clean_weight if ex == WEIGH_IN else is_clean)(n.get("body"))

    safe = [n for n, ex in matches
            if clean(n, ex) and (delete_weights or ex != WEIGH_IN)]
    targets = safe[:limit]

    weighs = sum(ex == WEIGH_IN for _, ex in matches)
    print(f"Found {len(rows)} notes ({weighs} weigh-ins); {len(safe)} selected for deletion.")
    for n, ex in matches:
        if not clean(n, ex):
            print(f"  KEEP in Joplin, check text: {ex} {n.get('body')!r:.60}")

    if not delete:
        TEST_DB.unlink(missing_ok=True)
        if DB.exists():
            copy_db(DB, TEST_DB)
        save(rows, TEST_DB)
        for n in targets[:10]:
            print(f"  would delete: {n['title']} {n['body']!r}")
        print(f"TEST RUN: nothing deleted. {len(targets)} notes would be. See {TEST_DB.name}.")
        return

    saved = save(rows, DB)
    if not targets:
        print("Imported. Nothing to delete.")
        return
    backups = DB.with_name("backups")
    backups.mkdir(exist_ok=True)
    copy_db(DB, backups / f"workouts-{datetime.now():%Y%m%d-%H%M%S-%f}.db")
    if not assume_yes and input(f"Type 'delete' to delete {len(targets)} notes: ") != "delete":
        print("Imported and backed up. Nothing deleted.")
        return
    done = 0
    for i, n in enumerate(targets, 1):
        if n["id"] in saved and saved[n["id"]] == n.get("body"):
            done += trash_note(token, n)
        if i % 100 == 0 or i == len(targets):
            print(f"  {i}/{len(targets)} checked, {done} deleted", flush=True)
    print(f"Deleted {done} of {len(targets)} notes. Any others were left in Joplin.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Import Joplin workout notes.")
    ap.add_argument("--delete", action="store_true", help="import for real and delete notes")
    ap.add_argument("--limit", type=int, help="delete at most this many notes")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    ap.add_argument("--delete-weigh-ins", action="store_true",
                    help="with --delete, also delete Weigh-in notes")
    args = ap.parse_args()
    if args.limit is not None and args.limit < 0:
        ap.error("--limit must be 0 or more")
    token = load_token()
    if not token:
        sys.exit(f"Add JOPLIN_TOKEN to {SECRETS}")
    try:
        run(token, args.delete, args.limit, args.yes, args.delete_weigh_ins)
    except requests.RequestException:  # message could include the token
        sys.exit(f"Request to Joplin at {BASE} failed. Is it running with Web Clipper on?")
    except RuntimeError as e:
        sys.exit(str(e))
