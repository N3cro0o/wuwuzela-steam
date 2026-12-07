import argparse
import math
import sqlite3

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

import base

DEFAULT_MODEL = "cardiffnlp/twitter-roberta-base-sentiment-latest"
REPORTS_DIR = base.PROJECT_DIR / "reports"
WEEK_MS = 7 * 24 * 3600 * 1000
Z = 1.96

SURFACE = "#ffffff"
TEXT_PRIMARY = "#191919"
TEXT_SECONDARY = "#666666"
GRID = "#e6e6e6"
STEAM_COLOR = "#257de0"
ROBERTA_COLOR = "#f47230"
EVENT_GROUPS = [
    ("release", "Release / expansion", "#00b894", True),
    ("update", "Update", "#f2a600", True),
    ("patch", "Patch", "#ee7fac", True),
    ("hotfix", "Hotfix", "#6a4ce2", "legendonly"),
    ("promo", "Promotion", "#ec4647", "legendonly"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS weekly_stats (
    app_id                 INTEGER NOT NULL,
    model_name             TEXT NOT NULL,
    week_start             TEXT NOT NULL,
    n_reviews              INTEGER NOT NULL,
    n_recommended          INTEGER NOT NULL,
    steam_positive_share   REAL,
    steam_ci_low           REAL,
    steam_ci_high          REAL,
    n_analyzed             INTEGER NOT NULL,
    n_roberta_positive     INTEGER NOT NULL,
    roberta_positive_share REAL,
    roberta_ci_low         REAL,
    roberta_ci_high        REAL,
    n_conflict             INTEGER NOT NULL,
    conflict_share         REAL,
    PRIMARY KEY (app_id, model_name, week_start)
)
"""


def wilson(successes, total):
    if total == 0:
        return math.nan, math.nan
    p = successes / total
    denominator = 1 + Z**2 / total
    centre = (p + Z**2 / (2 * total)) / denominator
    half = Z * math.sqrt(p * (1 - p) / total + Z**2 / (4 * total**2)) / denominator
    return centre - half, centre + half


def load_reviews(connection, app_id, model_name):
    reviews = pd.read_sql_query(
        """
        SELECT r.timestamp_created, r.voted_up, s.sentiment_label
        FROM reviews AS r
        LEFT JOIN review_sentiments AS s
          ON s.recommendationid = r.recommendationid
         AND s.model_name = ?
        WHERE r.app_id = ?
          AND r.timestamp_created IS NOT NULL
        """,
        connection,
        params=(model_name, app_id),
    )
    if reviews.empty:
        raise RuntimeError(f"No reviews for app {app_id}.")
    reviews["week_start"] = pd.to_datetime(reviews["timestamp_created"], unit="s").dt.to_period("W-SUN").dt.start_time
    reviews["analyzed"] = reviews["sentiment_label"].notna()
    reviews["roberta_positive"] = reviews["sentiment_label"].eq("positive")
    reviews["conflict"] = reviews["analyzed"] & (
        (reviews["voted_up"].eq(1) & reviews["sentiment_label"].eq("negative"))
        | (reviews["voted_up"].eq(0) & reviews["sentiment_label"].eq("positive"))
    )
    return reviews


def share(numerator, denominator):
    return numerator / denominator.where(denominator > 0)


def weekly_stats(reviews):
    grouped = reviews.groupby("week_start").agg(
        n_reviews=("voted_up", "size"),
        n_recommended=("voted_up", "sum"),
        n_analyzed=("analyzed", "sum"),
        n_roberta_positive=("roberta_positive", "sum"),
        n_conflict=("conflict", "sum"),
    )
    all_weeks = pd.date_range(grouped.index.min(), grouped.index.max(), freq="7D")
    weeks = grouped.reindex(all_weeks, fill_value=0).astype(int)
    weeks.index.name = "week_start"
    weeks = weeks.reset_index()

    steam_ci = [wilson(k, n) for k, n in zip(weeks["n_recommended"], weeks["n_reviews"])]
    roberta_ci = [wilson(k, n) for k, n in zip(weeks["n_roberta_positive"], weeks["n_analyzed"])]
    weeks["steam_positive_share"] = share(weeks["n_recommended"], weeks["n_reviews"])
    weeks["steam_ci_low"] = [low for low, _ in steam_ci]
    weeks["steam_ci_high"] = [high for _, high in steam_ci]
    weeks["roberta_positive_share"] = share(weeks["n_roberta_positive"], weeks["n_analyzed"])
    weeks["roberta_ci_low"] = [low for low, _ in roberta_ci]
    weeks["roberta_ci_high"] = [high for _, high in roberta_ci]
    weeks["conflict_share"] = share(weeks["n_conflict"], weeks["n_analyzed"])
    return weeks


def save_weekly_stats(connection, app_id, model_name, weeks):
    columns = [
        "week_start", "n_reviews", "n_recommended", "steam_positive_share", "steam_ci_low", "steam_ci_high",
        "n_analyzed", "n_roberta_positive", "roberta_positive_share", "roberta_ci_low", "roberta_ci_high",
        "n_conflict", "conflict_share",
    ]
    table = weeks[columns].copy()
    table["week_start"] = table["week_start"].dt.strftime("%Y-%m-%d")
    table.insert(0, "model_name", model_name)
    table.insert(0, "app_id", app_id)
    table = table.astype(object).where(table.notna(), None)
    with connection:
        existing = {row[1] for row in connection.execute("PRAGMA table_info(weekly_stats)")}
        if existing and existing != set(table.columns):
            connection.execute("DROP TABLE weekly_stats")
        connection.execute(SCHEMA)
        connection.execute(
            "DELETE FROM weekly_stats WHERE app_id = ? AND model_name = ?",
            (app_id, model_name),
        )
        placeholders = ", ".join("?" for _ in table.columns)
        connection.executemany(
            f"INSERT INTO weekly_stats ({', '.join(table.columns)}) VALUES ({placeholders})",
            table.itertuples(index=False, name=None),
        )


def load_events(connection, app_id):
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'view' AND name = 'timeline_events'"
    ).fetchone()
    if not exists:
        return pd.DataFrame(columns=["date", "category", "title", "group"])
    events = pd.read_sql_query(
        "SELECT date, category, title FROM timeline_events WHERE app_id = ? ORDER BY date",
        connection,
        params=(app_id,),
    )
    events["date"] = pd.to_datetime(events["date"])
    events["group"] = events["category"]
    return events


def clip_events(events, weeks):
    start = weeks["week_start"].min() - pd.Timedelta(days=7)
    end = weeks["week_start"].max() + pd.Timedelta(days=14)
    return events[(events["date"] >= start) & (events["date"] <= end)]


def game_name(connection, app_id):
    row = connection.execute("SELECT name FROM games WHERE app_id = ?", (app_id,)).fetchone()
    return row[0] if row and row[0] and row[0] != str(app_id) else f"app {app_id}"


def band(figure, weeks, low, high, color, name):
    valid = weeks.dropna(subset=[low, high])
    if valid.empty:
        return
    figure.add_trace(
        go.Scatter(
            x=pd.concat([valid["week_mid"], valid["week_mid"][::-1]]),
            y=pd.concat([valid[high], valid[low][::-1]]),
            fill="toself",
            fillcolor=color,
            opacity=0.15,
            line={"width": 0},
            hoverinfo="skip",
            name=f"{name}: uncertainty",
        ),
        row=1,
        col=1,
    )


def line(figure, weeks, column, positive_column, count_column, color, name):
    figure.add_trace(
        go.Scatter(
            x=weeks["week_mid"],
            y=weeks[column],
            mode="lines",
            line={"color": color, "width": 2},
            connectgaps=False,
            name=name,
            legendgroup=name,
            customdata=weeks[[positive_column, count_column, "week_label"]].to_numpy(),
            hovertemplate=(
                f"<b>{name}</b><br>week %{{customdata[2]}}<br>"
                "%{y:.0%} (%{customdata[0]:,} of %{customdata[1]:,} reviews)<extra></extra>"
            ),
        ),
        row=1,
        col=1,
    )


def add_events(figure, events):
    for group, label, color, visible in EVENT_GROUPS:
        subset = events[events["group"] == group]
        if subset.empty:
            continue
        xs, ys = [], []
        for date in subset["date"]:
            xs += [date, date, None]
            ys += [0, 1, None]
        figure.add_trace(
            go.Scatter(
                x=xs,
                y=ys,
                mode="lines",
                line={"color": color, "width": 1, "dash": "dot"},
                opacity=0.6,
                hoverinfo="skip",
                legendgroup=group,
                showlegend=False,
                visible=visible,
            ),
            row=1,
            col=1,
        )
        figure.add_trace(
            go.Scatter(
                x=subset["date"],
                y=[1.0] * len(subset),
                mode="markers",
                marker={"symbol": "triangle-down", "size": 11, "color": color, "line": {"color": SURFACE, "width": 2}},
                name=f"{label} ({len(subset)})",
                legendgroup=group,
                visible=visible,
                text=subset["title"],
                hovertemplate=f"<b>{label}</b><br>%{{x|%d.%m.%Y}}<br>%{{text}}<extra></extra>",
            ),
            row=1,
            col=1,
        )


def write_chart(app_id, name, weeks, events):
    weeks = weeks.copy()
    weeks["week_mid"] = weeks["week_start"] + pd.Timedelta(days=3, hours=12)
    weeks["week_label"] = (
        weeks["week_start"].dt.strftime("%d.%m") + "–" + (weeks["week_start"] + pd.Timedelta(days=6)).dt.strftime("%d.%m.%Y")
    )
    figure = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        row_heights=[0.72, 0.28],
        vertical_spacing=0.06,
        subplot_titles=(
            "Share of positive reviews per week",
            "Number of reviews per week",
        ),
    )
    band(figure, weeks, "steam_ci_low", "steam_ci_high", STEAM_COLOR, "Steam: recommended")
    line(figure, weeks, "steam_positive_share", "n_recommended", "n_reviews", STEAM_COLOR, "Steam: recommended")
    if weeks["n_analyzed"].sum() > 0:
        band(figure, weeks, "roberta_ci_low", "roberta_ci_high", ROBERTA_COLOR, "RoBERTa: positive text")
        line(figure, weeks, "roberta_positive_share", "n_roberta_positive", "n_analyzed", ROBERTA_COLOR, "RoBERTa: positive text")
    add_events(figure, clip_events(events, weeks))
    figure.add_trace(
        go.Bar(
            x=weeks["week_mid"],
            y=weeks["n_reviews"].where(weeks["n_reviews"] > 0),
            width=WEEK_MS * 0.85,
            marker={"color": "#9c9c9c", "line": {"width": 0}},
            customdata=weeks[["week_label"]].to_numpy(),
            name="Number of reviews",
            showlegend=False,
            hovertemplate="week %{customdata[0]}<br>%{y:,} reviews<extra></extra>",
        ),
        row=2,
        col=1,
    )
    figure.update_layout(
        title={"text": f"Review sentiment over time: {name}", "font": {"color": TEXT_PRIMARY}},
        plot_bgcolor=SURFACE,
        paper_bgcolor=SURFACE,
        font={"color": TEXT_SECONDARY},
        hovermode="closest",
        bargap=0.1,
        separators=", ",
        legend={"orientation": "h", "y": -0.12, "title": {"text": "Click to show/hide: "}},
        margin={"t": 90},
    )
    figure.update_annotations(font={"size": 13, "color": TEXT_SECONDARY})
    figure.update_xaxes(showgrid=False, linecolor=GRID)
    figure.update_yaxes(row=1, col=1, range=[0, 1.04], tickformat=".0%", gridcolor=GRID, zeroline=False)
    figure.update_yaxes(row=2, col=1, type="log", tickformat=",d", gridcolor=GRID)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORTS_DIR / f"{app_id}-sentiment-timeline.html"
    figure.write_html(path, include_plotlyjs="cdn")
    return path


def main():
    parser = argparse.ArgumentParser(description="Weekly time series of review sentiment.")
    parser.add_argument("--app-id", type=int, required=True)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--no-save", action="store_true", help="Do not save the weekly_stats table.")
    args = parser.parse_args()

    with sqlite3.connect(base.DB_PATH) as connection:
        reviews = load_reviews(connection, args.app_id, args.model)
        weeks = weekly_stats(reviews)
        if not args.no_save:
            save_weekly_stats(connection, args.app_id, args.model, weeks)
        events = load_events(connection, args.app_id)
        name = game_name(connection, args.app_id)
    path = write_chart(args.app_id, name, weeks, events)
    print(
        f"{name}: {len(weeks)} weeks, {int(weeks['n_reviews'].sum())} reviews, "
        f"{int(weeks['n_analyzed'].sum())} scored by RoBERTa, {len(events)} events. Chart: {path}"
    )


if __name__ == "__main__":
    main()
