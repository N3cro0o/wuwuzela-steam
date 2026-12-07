import csv
import json
import re
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
DB_PATH = PROJECT_DIR / "steam.db"

API_URL = (
    "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
    "?appid={app_id}&feeds=steam_community_announcements"
    "&count=1000&maxlength=0&format=json"
)

MANUAL_PATH = PROJECT_DIR / "news_manual.csv"

CATEGORIES = ["community", "promo", "awards", "announcement", "release",
              "update", "patch", "hotfix", "other"]
TIMELINE_CATEGORIES = ["release", "update", "patch", "hotfix", "promo"]

CATEGORY_RULES = [
    ("community", r"\bcommunity update\b"),
    ("other", r"console only|\bfor mac\b|\bmac only\b"),
    ("other", r"upgrade packs?|upgrade your edition|appearance offer|\bguide\b"),
    ("promo", r"\d+\s?%|\bsales?\b|\bdiscount|\boffer\b"),
    ("awards", r"steam awards|game awards|\bvote\b|\bnominat|\bbafta\b"
               r"|golden joystick|labor of love|\baccolades\b"),
    ("announcement", r"\b(coming|incoming|pre-patch|revealed|release date"
                     r"|announc\w*|save the date|days? (left|to go)"
                     r"|in \d+ days|later this week|reminder|dev blog"
                     r"|development (update|insight)|arrives on|releases \w+ \d"
                     r"|highlights|stress test|beta|playtest|tune in|redstreams"
                     r"|trailer|teaser|breakdown|summary|recap"
                     r"|all you need to know|info regarding|roadmap"
                     r"|look forward|panel from hell)\b"),
    ("other", r"system requirements|\bupdate (on|to)\b|\bprice update\b"),
    ("patch", r"\bpatch\s*\d+\.\d+\.\d+"),
    ("update", r"\bupdate\b"),
    ("patch", r"\bpatch(note)?\b"),
    ("hotfix", r"\bhot ?fix\b|\bfix\b"),
    ("release", r"enters early access|\bout now\b|\bavailable now\b"
                r"|\bis now available\b|\bis available now\b|\bhas launched\b"),
]
CATEGORY_RULES = [(name, re.compile(pattern, re.IGNORECASE))
                  for name, pattern in CATEGORY_RULES]

VERSION_PATTERN = re.compile(r"\b(\d+)\.(\d+)(?:\.(\d+))?([a-z])?\b", re.IGNORECASE)


def categorize(title, tags):
    for category, pattern in CATEGORY_RULES:
        if pattern.search(title):
            return category
    if "patchnotes" in tags:
        return "patch"
    return "other"


def version_of(title):
    match = VERSION_PATTERN.search(title)
    return match.group(0).lower() if match else None


SCHEMA = f"""
DROP VIEW IF EXISTS timeline_events;
DROP VIEW IF EXISTS news_view;
DROP TABLE IF EXISTS news;

CREATE TABLE news (
    gid        TEXT PRIMARY KEY,
    app_id     INTEGER NOT NULL REFERENCES games(app_id),
    date       INTEGER NOT NULL,
    title      TEXT NOT NULL,
    url        TEXT,
    author     TEXT,
    tags       TEXT,
    contents   TEXT,
    parts      INTEGER NOT NULL,
    category   TEXT NOT NULL
        CHECK (category IN ({", ".join(f"'{c}'" for c in CATEGORIES)})),
    version    TEXT,
    corrected  INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX idx_news_app_date ON news (app_id, date);

CREATE VIEW news_view AS
SELECT
    gid,
    app_id,
    datetime(date, 'unixepoch', 'localtime') AS date,
    category,
    version,
    corrected,
    title,
    parts,
    tags,
    url
FROM news;

CREATE VIEW timeline_events AS
SELECT *
FROM news_view
WHERE category IN ({", ".join(f"'{c}'" for c in TIMELINE_CATEGORIES)});
"""

INSERT_NEWS = """
INSERT INTO news (gid, app_id, date, title, url, author, tags, contents,
                  parts, category, version, corrected)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

PART_PATTERN = re.compile(r"[\[(]?\s*\bpart\s*\d+(\s*/\s*\d+)?.*$", re.IGNORECASE)


def base_title(title):
    return PART_PATTERN.sub("", title).rstrip(" -—").strip()


def day_of(timestamp):
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).date()


def fetch_news(app_id):
    request = urllib.request.Request(
        API_URL.format(app_id=app_id),
        headers={"User-Agent": "student-steam-project"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        data = json.load(response)
    return data["appnews"]["newsitems"]


def merge_duplicates(items):
    groups = {}
    for item in items:
        if not item.get("gid") or not item.get("title"):
            continue
        key = (day_of(int(item["date"])), base_title(item["title"]).lower())
        groups.setdefault(key, []).append(item)

    merged = []
    for group in groups.values():
        group.sort(key=lambda x: x["title"])
        main = next((x for x in group if "patchnotes" in (x.get("tags") or [])),
                    group[0])
        contents = []
        for x in group:
            text = x.get("contents") or ""
            if text and text not in contents:
                contents.append(text)
        tags = sorted({t for x in group for t in (x.get("tags") or [])})
        merged.append({
            **main,
            "title": group[0]["title"],
            "date": min(int(x["date"]) for x in group),
            "contents": "\n\n".join(contents),
            "tags": tags,
            "parts": len(group),
        })
    return merged


def load_manual():
    if not MANUAL_PATH.exists():
        return {}
    with open(MANUAL_PATH, encoding="utf-8", newline="") as file:
        return {row["gid"].strip(): row for row in csv.DictReader(file)
                if (row.get("gid") or "").strip()}


def news_to_row(app_id, item, manual):
    title = item["title"]
    category = categorize(title, item["tags"])
    corrected = 0
    fix = manual.get(str(item["gid"]))
    if fix:
        category = (fix.get("category") or "").strip() or category
        corrected = 1
    return (
        str(item["gid"]),
        app_id,
        int(item["date"]),
        title,
        item.get("url"),
        item.get("author"),
        ",".join(item["tags"]),
        item.get("contents"),
        item["parts"],
        category,
        version_of(title),
        corrected,
    )


def main():
    if not DB_PATH.exists():
        print(f"File {DB_PATH.name} not found. Run base.py first.")
        return

    connection = sqlite3.connect(DB_PATH)
    connection.execute("PRAGMA foreign_keys = ON")
    games = connection.execute("SELECT app_id, name FROM games ORDER BY app_id").fetchall()
    if not games:
        print("The games table is empty. Run base.py first.")
        return

    fetched = {}
    for app_id, name in games:
        try:
            fetched[app_id] = fetch_news(app_id)
        except Exception as error:
            print(f"ERROR: could not fetch {name} ({app_id}): {error}")
            print("The database was not changed. Try again later.")
            return
        time.sleep(1)

    manual = load_manual()
    print(f"Manual corrections from {MANUAL_PATH.name}: {len(manual)}")

    with connection:
        connection.executescript(SCHEMA)
        for app_id, name in games:
            raw = fetched[app_id]
            merged = merge_duplicates(raw)
            connection.executemany(INSERT_NEWS, [news_to_row(app_id, x, manual) for x in merged])

            counts = dict(connection.execute(
                "SELECT category, COUNT(*) FROM news WHERE app_id = ? GROUP BY category",
                (app_id,),
            ).fetchall())
            summary = ", ".join(f"{c}: {counts.get(c, 0)}" for c in CATEGORIES)
            print(f"{name} ({app_id}): fetched {len(raw)}, after merging {len(merged)} ({summary})")

    total, timeline = connection.execute(
        "SELECT (SELECT COUNT(*) FROM news), (SELECT COUNT(*) FROM timeline_events)"
    ).fetchone()
    connection.close()
    print(f"Done: {total} announcements in the news table, "
          f"{timeline} of them in the timeline_events view.")


if __name__ == "__main__":
    main()
