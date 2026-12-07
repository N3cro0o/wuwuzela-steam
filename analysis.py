import argparse
import math
import re
import sqlite3
from datetime import datetime, timezone

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

import base


DEFAULT_MODEL = "cardiffnlp/twitter-roberta-base-sentiment-latest"
DEFAULT_IRONY_MODEL = "cardiffnlp/twitter-roberta-base-irony"
DEFAULT_EMOTION_MODEL = "SamLowe/roberta-base-go_emotions"
REPORTS_DIR = base.PROJECT_DIR / "reports"
MODEL_LABELS = ("negative", "neutral", "positive")
IRONY_LABELS = ("non_irony", "irony")
CHUNK_MAX_TOKENS = 500
PLAYTIME_BIN_EDGES = [0, 1, 10, 50, 100, 500, float("inf")]
PLAYTIME_GROUP_LABELS = ["<1 h", "1–10 h", "10–50 h", "50–100 h", "100–500 h", "500+ h"]
ANALYSIS_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_sentiments (
    recommendationid INTEGER NOT NULL REFERENCES reviews(recommendationid),
    model_name       TEXT NOT NULL,
    sentiment_label  TEXT NOT NULL CHECK (sentiment_label IN ('negative', 'neutral', 'positive')),
    p_negative       REAL NOT NULL,
    p_neutral        REAL NOT NULL,
    p_positive       REAL NOT NULL,
    sentiment_score  REAL NOT NULL,
    analyzed_at      TEXT NOT NULL,
    PRIMARY KEY (recommendationid, model_name)
);

CREATE TABLE IF NOT EXISTS review_irony (
    recommendationid       INTEGER NOT NULL REFERENCES reviews(recommendationid),
    sentiment_model_name   TEXT NOT NULL,
    irony_model_name       TEXT NOT NULL,
    irony_label            TEXT NOT NULL CHECK (irony_label IN ('non_irony', 'irony')),
    p_non_irony             REAL NOT NULL,
    p_irony                 REAL NOT NULL,
    analyzed_at             TEXT NOT NULL,
    PRIMARY KEY (recommendationid, sentiment_model_name, irony_model_name)
);

CREATE TABLE IF NOT EXISTS playtime_sentiment (
    app_id         INTEGER NOT NULL,
    model_name     TEXT NOT NULL,
    playtime_group TEXT NOT NULL,
    review_count   INTEGER NOT NULL,
    mean_score     REAL NOT NULL,
    positive_share REAL NOT NULL,
    PRIMARY KEY (app_id, model_name, playtime_group)
);

CREATE TABLE IF NOT EXISTS review_emotions (
    recommendationid INTEGER NOT NULL REFERENCES reviews(recommendationid),
    model_name       TEXT NOT NULL,
    emotion          TEXT NOT NULL,
    probability      REAL NOT NULL CHECK (probability >= 0 AND probability <= 1),
    analyzed_at      TEXT NOT NULL,
    PRIMARY KEY (recommendationid, model_name, emotion)
);

CREATE TABLE IF NOT EXISTS playtime_emotions (
    app_id           INTEGER NOT NULL,
    model_name       TEXT NOT NULL,
    playtime_group   TEXT NOT NULL,
    emotion          TEXT NOT NULL,
    review_count     INTEGER NOT NULL,
    mean_probability REAL NOT NULL,
    PRIMARY KEY (app_id, model_name, playtime_group, emotion)
);
"""


def create_model(model_name):
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = AutoModelForSequenceClassification.from_pretrained(model_name)
    id_to_label = {
        int(index): str(label).strip().lower()
        for index, label in model.config.id2label.items()
    }
    label_indices = {}
    for index, label in id_to_label.items():
        normalized = re.sub(r"[^a-z]", "", label)
        if normalized in MODEL_LABELS:
            label_indices[normalized] = index

    if set(label_indices) != set(MODEL_LABELS):
        if (
            model_name == DEFAULT_MODEL
            and all(label.startswith("label_") for label in id_to_label.values())
        ):
            label_indices = {label: index for index, label in enumerate(MODEL_LABELS)}
        else:
            raise ValueError(
                f"Model {model_name!r} must provide negative, neutral and positive labels; "
                f"found {id_to_label}"
            )

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model.to(device)
    model.eval()
    return tokenizer, model, label_indices, device


def split_into_chunks(texts, tokenizer, max_tokens=CHUNK_MAX_TOKENS):
    chunks = []
    for text_index, text in enumerate(texts):
        ids = tokenizer(text, add_special_tokens=False)["input_ids"]
        chunk_count = max(1, math.ceil(len(ids) / max_tokens))
        if chunk_count == 1:
            chunks.append((text_index, text, len(ids)))
            continue
        chunk_size = math.ceil(len(ids) / chunk_count)
        for k in range(chunk_count):
            part = ids[k * chunk_size : (k + 1) * chunk_size]
            chunks.append((text_index, tokenizer.decode(part), len(part)))
    return chunks


def chunked_probabilities(texts, tokenizer, model, device, activation, batch_size):
    chunks = split_into_chunks(texts, tokenizer)
    order = sorted(range(len(chunks)), key=lambda j: chunks[j][2])
    sums = [None] * len(texts)
    weights = [0] * len(texts)
    for start in range(0, len(order), batch_size):
        batch_indices = order[start : start + batch_size]
        inputs = tokenizer(
            [chunks[j][1] for j in batch_indices],
            padding=True,
            truncation=True,
            max_length=512,
            return_tensors="pt",
        )
        inputs = {key: value.to(device) for key, value in inputs.items()}
        with torch.inference_mode():
            probabilities = activation(model(**inputs).logits).cpu()
        for j, row in zip(batch_indices, probabilities):
            text_index, _, token_count = chunks[j]
            weight = max(token_count, 1)
            weighted = row * weight
            sums[text_index] = (
                weighted if sums[text_index] is None else sums[text_index] + weighted
            )
            weights[text_index] += weight
    return [total / weight for total, weight in zip(sums, weights)]


def softmax_last_dim(logits):
    return torch.softmax(logits, dim=-1)


def predict_batch(texts, tokenizer, model, label_indices, device):
    probabilities = chunked_probabilities(
        texts, tokenizer, model, device, softmax_last_dim, len(texts)
    )

    results = []
    for row in probabilities:
        scores = {label: float(row[index]) for label, index in label_indices.items()}
        label = max(scores, key=scores.get)
        results.append(
            {
                "sentiment_label": label,
                "p_negative": scores["negative"],
                "p_neutral": scores["neutral"],
                "p_positive": scores["positive"],
                "sentiment_score": scores["positive"] - scores["negative"],
            }
        )
    return results


def ensure_schema(connection):
    existing_tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if not {"games", "reviews"}.issubset(existing_tables):
        raise RuntimeError(
            f"Database {base.DB_PATH} has no imported reviews. Run `python base.py` first."
        )
    connection.executescript(ANALYSIS_SCHEMA)


def analyze_reviews(connection, app_id, language, model_name, batch_size):
    language_filter = "" if language == "all" else "AND lower(r.language) = ?"
    parameters = [model_name, app_id]
    if language != "all":
        parameters.append(language.lower())
    query = f"""
        SELECT r.recommendationid, r.review
        FROM reviews AS r
        LEFT JOIN review_sentiments AS s
          ON s.recommendationid = r.recommendationid
         AND s.model_name = ?
        WHERE r.app_id = ?
          AND s.recommendationid IS NULL
          AND trim(coalesce(r.review, '')) <> ''
          {language_filter}
        ORDER BY r.recommendationid
    """
    pending = connection.execute(query, parameters).fetchall()
    if not pending:
        print(f"No unanalyzed reviews for app {app_id} and model {model_name}.")
        return

    tokenizer, model, label_indices, device = create_model(model_name)
    analyzed_at = datetime.now(timezone.utc).isoformat()
    rows = []
    for start in range(0, len(pending), batch_size):
        batch = pending[start : start + batch_size]
        predictions = predict_batch(
            [review for _, review in batch],
            tokenizer,
            model,
            label_indices,
            device,
        )
        rows.extend(
            (
                review_id,
                model_name,
                prediction["sentiment_label"],
                prediction["p_negative"],
                prediction["p_neutral"],
                prediction["p_positive"],
                prediction["sentiment_score"],
                analyzed_at,
            )
            for (review_id, _), prediction in zip(batch, predictions)
        )
        print(f"Analyzed {min(start + len(batch), len(pending))}/{len(pending)} reviews.")

    with connection:
        connection.executemany(
            """
            INSERT INTO review_sentiments (
                recommendationid, model_name, sentiment_label,
                p_negative, p_neutral, p_positive, sentiment_score, analyzed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(recommendationid, model_name) DO UPDATE SET
                sentiment_label = excluded.sentiment_label,
                p_negative = excluded.p_negative,
                p_neutral = excluded.p_neutral,
                p_positive = excluded.p_positive,
                sentiment_score = excluded.sentiment_score,
                analyzed_at = excluded.analyzed_at
            """,
            rows,
        )
    print(f"Saved sentiment for {len(rows)} reviews.")


def create_irony_model(model_name):
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = AutoModelForSequenceClassification.from_pretrained(model_name)
    configured_labels = {
        int(index): re.sub(r"[^a-z]", "", str(label).strip().lower())
        for index, label in model.config.id2label.items()
    }
    label_indices = {}
    for index, label in configured_labels.items():
        if label == "nonirony":
            label_indices["non_irony"] = index
        elif label == "irony":
            label_indices["irony"] = index
    if set(label_indices) != set(IRONY_LABELS):
        if (
            model_name == DEFAULT_IRONY_MODEL
            and model.config.num_labels == 2
            and all(label.startswith("label") for label in configured_labels.values())
        ):
            label_indices = {"non_irony": 0, "irony": 1}
        else:
            raise ValueError(
                f"Model {model_name!r} must provide non_irony and irony labels; "
                f"found {configured_labels}"
            )

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model.to(device)
    model.eval()
    return tokenizer, model, label_indices, device


def predict_irony_batch(texts, tokenizer, model, label_indices, device):
    normalized_texts = []
    for text in texts:
        words = [
            "@user" if word.startswith("@") and len(word) > 1
            else "http" if word.startswith("http")
            else word
            for word in text.split()
        ]
        normalized_texts.append(" ".join(words))

    probabilities = chunked_probabilities(
        normalized_texts, tokenizer, model, device, softmax_last_dim, len(texts)
    )

    predictions = []
    for row in probabilities:
        scores = {
            label: float(row[index])
            for label, index in label_indices.items()
        }
        label = max(scores, key=scores.get)
        predictions.append(
            {
                "irony_label": label,
                "p_non_irony": scores["non_irony"],
                "p_irony": scores["irony"],
            }
        )
    return predictions


def analyze_conflicting_reviews(
    connection, app_id, sentiment_model_name, irony_model_name, batch_size
):
    with connection:
        connection.execute(
            """
            DELETE FROM review_irony
            WHERE sentiment_model_name = ?
              AND irony_model_name = ?
              AND recommendationid IN (
                  SELECT recommendationid FROM reviews WHERE app_id = ?
              )
              AND recommendationid NOT IN (
                  SELECT r.recommendationid
                  FROM reviews AS r
                  JOIN review_sentiments AS s
                    ON s.recommendationid = r.recommendationid
                   AND s.model_name = ?
                  WHERE r.app_id = ?
                    AND lower(r.language) = 'english'
                    AND (
                        (r.voted_up = 1 AND s.sentiment_label = 'negative')
                        OR (r.voted_up = 0 AND s.sentiment_label = 'positive')
                    )
              )
            """,
            (
                sentiment_model_name,
                irony_model_name,
                app_id,
                sentiment_model_name,
                app_id,
            ),
        )

    candidates = connection.execute(
        """
        SELECT r.recommendationid, r.review
        FROM reviews AS r
        JOIN review_sentiments AS s
          ON s.recommendationid = r.recommendationid
         AND s.model_name = ?
        LEFT JOIN review_irony AS i
          ON i.recommendationid = r.recommendationid
         AND i.sentiment_model_name = ?
         AND i.irony_model_name = ?
        WHERE r.app_id = ?
          AND lower(r.language) = 'english'
          AND i.recommendationid IS NULL
          AND (
              (r.voted_up = 1 AND s.sentiment_label = 'negative')
              OR (r.voted_up = 0 AND s.sentiment_label = 'positive')
          )
        ORDER BY r.recommendationid
        """,
        (sentiment_model_name, sentiment_model_name, irony_model_name, app_id),
    ).fetchall()
    if not candidates:
        print("No unanalyzed English reviews conflict with the Steam recommendation.")
        return

    tokenizer, model, label_indices, device = create_irony_model(irony_model_name)
    analyzed_at = datetime.now(timezone.utc).isoformat()
    rows = []
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        predictions = predict_irony_batch(
            [review for _, review in batch],
            tokenizer,
            model,
            label_indices,
            device,
        )
        rows.extend(
            (
                review_id,
                sentiment_model_name,
                irony_model_name,
                prediction["irony_label"],
                prediction["p_non_irony"],
                prediction["p_irony"],
                analyzed_at,
            )
            for (review_id, _), prediction in zip(batch, predictions)
        )
        print(
            f"Checked {min(start + len(batch), len(candidates))}/"
            f"{len(candidates)} conflicting reviews for irony."
        )

    with connection:
        connection.executemany(
            """
            INSERT INTO review_irony (
                recommendationid, sentiment_model_name, irony_model_name,
                irony_label, p_non_irony, p_irony, analyzed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(recommendationid, sentiment_model_name, irony_model_name)
            DO UPDATE SET
                irony_label = excluded.irony_label,
                p_non_irony = excluded.p_non_irony,
                p_irony = excluded.p_irony,
                analyzed_at = excluded.analyzed_at
            """,
            rows,
        )
    print(f"Saved irony predictions for {len(rows)} conflicting reviews.")


def create_emotion_model(model_name):
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = AutoModelForSequenceClassification.from_pretrained(model_name)
    id_to_label = {
        int(index): str(label).strip().lower()
        for index, label in model.config.id2label.items()
    }
    emotion_labels = [
        id_to_label[index] for index in sorted(id_to_label)
    ]
    if (
        model.config.num_labels != 28
        or len(set(emotion_labels)) != 28
        or any(label.startswith("label_") for label in emotion_labels)
        or model.config.problem_type != "multi_label_classification"
    ):
        raise ValueError(
            f"Model {model_name!r} must be the 28-label multi-label GoEmotions model."
        )

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model.to(device)
    model.eval()
    return tokenizer, model, emotion_labels, device


def predict_emotion_batch(texts, tokenizer, model, emotion_labels, device):
    probabilities = chunked_probabilities(
        texts, tokenizer, model, device, torch.sigmoid, len(texts)
    )

    return [
        {
            emotion: float(probability)
            for emotion, probability in zip(emotion_labels, row)
        }
        for row in probabilities
    ]


def analyze_emotions(connection, app_id, model_name, batch_size):
    pending = connection.execute(
        """
        SELECT r.recommendationid, r.review
        FROM reviews AS r
        WHERE r.app_id = ?
          AND lower(r.language) = 'english'
          AND trim(coalesce(r.review, '')) <> ''
          AND NOT EXISTS (
              SELECT 1
              FROM review_emotions AS e
              WHERE e.recommendationid = r.recommendationid
                AND e.model_name = ?
          )
        ORDER BY r.recommendationid
        """,
        (app_id, model_name),
    ).fetchall()
    if not pending:
        print(f"No unanalyzed English reviews for emotion model {model_name}.")
        return

    tokenizer, model, emotion_labels, device = create_emotion_model(model_name)
    analyzed_at = datetime.now(timezone.utc).isoformat()
    rows = []
    for start in range(0, len(pending), batch_size):
        batch = pending[start : start + batch_size]
        predictions = predict_emotion_batch(
            [review for _, review in batch],
            tokenizer,
            model,
            emotion_labels,
            device,
        )
        rows.extend(
            (
                review_id,
                model_name,
                emotion,
                probability,
                analyzed_at,
            )
            for (review_id, _), scores in zip(batch, predictions)
            for emotion, probability in scores.items()
        )
        print(
            f"Analyzed emotions for {min(start + len(batch), len(pending))}/"
            f"{len(pending)} reviews."
        )

    with connection:
        connection.executemany(
            """
            INSERT INTO review_emotions (
                recommendationid, model_name, emotion, probability, analyzed_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(recommendationid, model_name, emotion)
            DO UPDATE SET
                probability = excluded.probability,
                analyzed_at = excluded.analyzed_at
            """,
            rows,
        )
    print(
        f"Saved {len(rows)} emotion scores for {len(pending)} English reviews."
    )


def load_reviews(connection, app_id, model_name, language):
    language_filter = "" if language == "all" else "AND lower(r.language) = ?"
    parameters = [model_name, app_id]
    if language != "all":
        parameters.append(language.lower())
    reviews = pd.read_sql_query(
        f"""
        SELECT r.recommendationid, r.playtime_at_review,
               r.language, s.sentiment_label, s.sentiment_score
        FROM reviews AS r
        JOIN review_sentiments AS s
          ON s.recommendationid = r.recommendationid
         AND s.model_name = ?
        WHERE r.app_id = ?
          AND trim(coalesce(r.review, '')) <> ''
          {language_filter}
        """,
        connection,
        params=parameters,
    )
    if reviews.empty:
        raise RuntimeError(
            f"No analyzed reviews for app {app_id}. Check the language filter and model run."
        )

    reviews["positive"] = (reviews["sentiment_label"] == "positive").astype(float)
    reviews["playtime_hours"] = (
        pd.to_numeric(reviews["playtime_at_review"], errors="coerce") / 60
    )
    missing_playtime = int(reviews["playtime_hours"].isna().sum())
    if missing_playtime:
        print(f"Excluding {missing_playtime} reviews without playtime data.")
    reviews = reviews.dropna(subset=["playtime_hours"])
    if reviews.empty:
        raise RuntimeError(f"No analyzed reviews with playtime data for app {app_id}.")
    return reviews


def save_playtime_aggregates(connection, app_id, model_name, reviews):
    reviews = reviews.copy()
    reviews["playtime_group"] = pd.cut(
        reviews["playtime_hours"],
        bins=PLAYTIME_BIN_EDGES,
        labels=PLAYTIME_GROUP_LABELS,
        right=False,
    )
    playtime = (
        reviews.dropna(subset=["playtime_group"])
        .groupby("playtime_group", observed=True)
        .agg(
            review_count=("sentiment_score", "size"),
            mean_score=("sentiment_score", "mean"),
            positive_share=("positive", "mean"),
        )
        .reset_index()
    )
    if playtime.empty:
        raise RuntimeError("No reviews have a valid playtime value for grouping.")

    with connection:
        connection.execute(
            "DELETE FROM playtime_sentiment WHERE app_id = ? AND model_name = ?",
            (app_id, model_name),
        )
        connection.executemany(
            """
            INSERT INTO playtime_sentiment
                (app_id, model_name, playtime_group, review_count, mean_score, positive_share)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    app_id,
                    model_name,
                    str(row.playtime_group),
                    int(row.review_count),
                    float(row.mean_score),
                    float(row.positive_share),
                )
                for row in playtime.itertuples(index=False)
            ],
        )
    return playtime


def save_playtime_emotions(connection, app_id, model_name):
    emotions = pd.read_sql_query(
        """
        SELECT e.recommendationid, e.emotion, e.probability,
               r.playtime_at_review
        FROM review_emotions AS e
        JOIN reviews AS r
          ON r.recommendationid = e.recommendationid
        WHERE r.app_id = ? AND e.model_name = ?
          AND lower(r.language) = 'english'
        """,
        connection,
        params=(app_id, model_name),
    )
    if emotions.empty:
        raise RuntimeError(f"No emotion scores available for app {app_id}.")

    emotions["playtime_hours"] = (
        pd.to_numeric(emotions["playtime_at_review"], errors="coerce") / 60
    )
    emotions["playtime_group"] = pd.cut(
        emotions["playtime_hours"],
        bins=PLAYTIME_BIN_EDGES,
        labels=PLAYTIME_GROUP_LABELS,
        right=False,
    )
    missing_playtime = emotions.loc[
        emotions["playtime_group"].isna(), "recommendationid"
    ].nunique()
    if missing_playtime:
        print(
            f"Excluding {missing_playtime} English reviews without "
            "usable playtime from emotion aggregates."
        )
    aggregates = (
        emotions.dropna(subset=["playtime_group"])
        .groupby(["playtime_group", "emotion"], observed=True)
        .agg(
            review_count=("recommendationid", "nunique"),
            mean_probability=("probability", "mean"),
        )
        .reset_index()
    )
    if aggregates.empty:
        return aggregates

    with connection:
        connection.execute(
            "DELETE FROM playtime_emotions WHERE app_id = ? AND model_name = ?",
            (app_id, model_name),
        )
        connection.executemany(
            """
            INSERT INTO playtime_emotions (
                app_id, model_name, playtime_group, emotion,
                review_count, mean_probability
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    app_id,
                    model_name,
                    str(row.playtime_group),
                    row.emotion,
                    int(row.review_count),
                    float(row.mean_probability),
                )
                for row in aggregates.itertuples(index=False)
            ],
        )
    return aggregates


def write_report(app_id, playtime):
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    chart = px.bar(
        playtime,
        x="playtime_group",
        y="mean_score",
        color="positive_share",
        hover_data=["review_count", "positive_share"],
        title=f"RoBERTa sentiment by playtime — app {app_id}",
        labels={
            "playtime_group": "Playtime at review",
            "mean_score": "Mean p(positive) − p(negative)",
            "positive_share": "Share of positive reviews",
        },
        color_continuous_scale="RdYlGn",
    )
    chart.add_hline(y=0, line_dash="dot", line_color="gray")
    chart.write_html(
        REPORTS_DIR / f"{app_id}-sentiment-playtime.html",
        include_plotlyjs="cdn",
    )
    playtime.to_csv(REPORTS_DIR / f"{app_id}-sentiment-playtime.csv", index=False)
    print(f"Report saved under {REPORTS_DIR}.")


def write_emotion_report(app_id, emotion_aggregates):
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    emotion_order = (
        emotion_aggregates.groupby("emotion")["mean_probability"]
        .mean()
        .sort_values(ascending=False)
        .index.tolist()
    )
    values = emotion_aggregates.pivot(
        index="emotion", columns="playtime_group", values="mean_probability"
    ).reindex(index=emotion_order, columns=PLAYTIME_GROUP_LABELS)
    counts = emotion_aggregates.pivot(
        index="emotion", columns="playtime_group", values="review_count"
    ).reindex(index=emotion_order, columns=PLAYTIME_GROUP_LABELS)
    figure = go.Figure(
        data=go.Heatmap(
            x=PLAYTIME_GROUP_LABELS,
            y=emotion_order,
            z=values.to_numpy(),
            customdata=counts.fillna(0).to_numpy(),
            colorscale="Viridis",
            zmin=0,
            zmax=1,
            colorbar={"title": "Mean probability"},
            hovertemplate=(
                "Emotion: %{y}<br>Playtime: %{x}"
                "<br>Mean probability: %{z:.3f}"
                "<br>Reviews: %{customdata}<extra></extra>"
            ),
        )
    )
    figure.update_layout(
        title=f"Emotions by reviewer playtime — app {app_id}",
        xaxis_title="Playtime at review",
        yaxis_title="Emotion",
        height=850,
    )
    figure.write_html(
        REPORTS_DIR / f"{app_id}-emotions-playtime.html",
        include_plotlyjs="cdn",
    )
    emotion_aggregates.to_csv(
        REPORTS_DIR / f"{app_id}-emotions-playtime.csv", index=False
    )
    print(f"Emotion report saved under {REPORTS_DIR}.")


def export_review_results(connection, app_id, model_name, language):
    language_filter = "" if language == "all" else "AND lower(r.language) = ?"
    parameters = [model_name, model_name, DEFAULT_IRONY_MODEL, app_id]
    if language != "all":
        parameters.append(language.lower())
    reviews = pd.read_sql_query(
        f"""
        SELECT r.recommendationid, r.app_id, r.language, r.review,
               r.timestamp_created, r.voted_up, r.playtime_at_review,
               s.sentiment_label, s.p_negative, s.p_neutral, s.p_positive,
               s.sentiment_score, i.irony_label, i.p_non_irony, i.p_irony
        FROM reviews AS r
        JOIN review_sentiments AS s
          ON s.recommendationid = r.recommendationid
         AND s.model_name = ?
        LEFT JOIN review_irony AS i
          ON i.recommendationid = r.recommendationid
         AND i.sentiment_model_name = ?
         AND i.irony_model_name = ?
        WHERE r.app_id = ?
          {language_filter}
        ORDER BY r.timestamp_created DESC
        """,
        connection,
        params=parameters,
    )
    reviews["timestamp_created"] = pd.to_datetime(
        reviews["timestamp_created"], unit="s", utc=True, errors="coerce"
    )
    reviews["playtime_hours"] = (
        pd.to_numeric(reviews["playtime_at_review"], errors="coerce") / 60
    )
    emotion_scores = pd.read_sql_query(
        """
        SELECT e.recommendationid, r.playtime_at_review,
               s.sentiment_label, r.voted_up, e.emotion, e.probability
        FROM review_emotions AS e
        JOIN reviews AS r
          ON r.recommendationid = e.recommendationid
        LEFT JOIN review_sentiments AS s
          ON s.recommendationid = r.recommendationid
         AND s.model_name = ?
        WHERE r.app_id = ? AND e.model_name = ?
        ORDER BY e.recommendationid, e.emotion
        """,
        connection,
        params=(model_name, app_id, DEFAULT_EMOTION_MODEL),
    )
    emotion_scores["playtime_hours"] = (
        pd.to_numeric(emotion_scores["playtime_at_review"], errors="coerce") / 60
    )
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    csv_output = REPORTS_DIR / f"{app_id}-sentiment-reviews.csv"
    reviews.to_csv(csv_output, index=False, encoding="utf-8-sig")
    emotion_csv_output = REPORTS_DIR / f"{app_id}-emotion-scores.csv"
    emotion_scores.to_csv(
        emotion_csv_output, index=False, encoding="utf-8-sig"
    )

    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill

    excel_reviews = reviews.copy()
    emotion_meta = emotion_scores.drop_duplicates("recommendationid")[
        ["recommendationid", "playtime_at_review", "sentiment_label",
         "voted_up", "playtime_hours"]
    ]
    emotion_wide = emotion_scores.pivot(
        index="recommendationid", columns="emotion", values="probability"
    ).reset_index()
    emotion_wide.columns.name = None
    emotion_excel = emotion_meta.merge(emotion_wide, on="recommendationid")
    emotion_names = [
        column for column in emotion_wide.columns if column != "recommendationid"
    ]
    excel_reviews["timestamp_created"] = excel_reviews["timestamp_created"].dt.strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )
    for column in excel_reviews.select_dtypes(include="object").columns:
        excel_reviews[column] = excel_reviews[column].map(
            lambda value: ILLEGAL_CHARACTERS_RE.sub(" ", value) if isinstance(value, str) else value
        )
    xlsx_output = REPORTS_DIR / f"{app_id}-sentiment-reviews.xlsx"
    with pd.ExcelWriter(xlsx_output, engine="openpyxl") as writer:
        excel_reviews.to_excel(writer, sheet_name="Reviews", index=False)
        emotion_excel.to_excel(writer, sheet_name="Emotion scores", index=False)
        worksheet = writer.sheets["Reviews"]
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions
        worksheet.sheet_view.showGridLines = False
        worksheet.row_dimensions[1].height = 30

        widths = {
            "recommendationid": 18,
            "app_id": 10,
            "language": 14,
            "review": 85,
            "timestamp_created": 25,
            "voted_up": 12,
            "playtime_at_review": 20,
            "sentiment_label": 18,
            "p_negative": 14,
            "p_neutral": 14,
            "p_positive": 14,
            "sentiment_score": 24,
            "irony_label": 18,
            "p_non_irony": 14,
            "p_irony": 14,
            "playtime_hours": 16,
        }
        columns_by_name = {
            cell.value: cell.column for cell in worksheet[1]
        }
        for column, width in widths.items():
            column_letter = worksheet.cell(
                row=1, column=columns_by_name[column]
            ).column_letter
            worksheet.column_dimensions[column_letter].width = width

        header_fill = PatternFill("solid", fgColor="243B53")
        for cell in worksheet[1]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center", wrap_text=True)

        for row_number in range(2, worksheet.max_row + 1):
            worksheet.row_dimensions[row_number].height = 60
            worksheet.cell(
                row_number, columns_by_name["recommendationid"]
            ).number_format = "0"
            worksheet.cell(
                row_number, columns_by_name["app_id"]
            ).number_format = "0"
            worksheet.cell(
                row_number, columns_by_name["review"]
            ).alignment = Alignment(
                vertical="top", wrap_text=True
            )
            for name in (
                "p_negative",
                "p_neutral",
                "p_positive",
                "sentiment_score",
                "p_non_irony",
                "p_irony",
                "playtime_hours",
            ):
                worksheet.cell(
                    row_number, columns_by_name[name]
                ).number_format = "0.0000"
            for name in (
                "timestamp_created",
                "voted_up",
                "playtime_at_review",
                "sentiment_label",
                "irony_label",
            ):
                worksheet.cell(
                    row_number, columns_by_name[name]
                ).alignment = Alignment(vertical="top")

        emotion_worksheet = writer.sheets["Emotion scores"]
        emotion_worksheet.freeze_panes = "A2"
        emotion_worksheet.auto_filter.ref = emotion_worksheet.dimensions
        emotion_worksheet.sheet_view.showGridLines = False
        emotion_worksheet.row_dimensions[1].height = 30
        emotion_widths = {
            "recommendationid": 18,
            "playtime_at_review": 20,
            "sentiment_label": 18,
            "voted_up": 12,
            "playtime_hours": 16,
            **{name: 14 for name in emotion_names},
        }
        emotion_columns = {
            cell.value: cell.column for cell in emotion_worksheet[1]
        }
        for name, width in emotion_widths.items():
            letter = emotion_worksheet.cell(
                row=1, column=emotion_columns[name]
            ).column_letter
            emotion_worksheet.column_dimensions[letter].width = width
        for cell in emotion_worksheet[1]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        for row_number in range(2, emotion_worksheet.max_row + 1):
            emotion_worksheet.cell(
                row_number, emotion_columns["recommendationid"]
            ).number_format = "0"
            for name in ("playtime_hours", *emotion_names):
                emotion_worksheet.cell(
                    row_number, emotion_columns[name]
                ).number_format = "0.0000"

    print(
        f"Per-review results saved to {csv_output} and {xlsx_output}; "
        f"emotion scores also exported to {emotion_csv_output}."
    )


def show_review(connection, app_id, review_id, model_name):
    row = connection.execute(
        """
        SELECT r.review, r.playtime_at_review, s.sentiment_label,
               s.p_negative, s.p_neutral, s.p_positive, s.sentiment_score,
               i.irony_label, i.p_irony
        FROM reviews AS r
        LEFT JOIN review_sentiments AS s
          ON s.recommendationid = r.recommendationid
         AND s.model_name = ?
        LEFT JOIN review_irony AS i
          ON i.recommendationid = r.recommendationid
         AND i.sentiment_model_name = ?
         AND i.irony_model_name = ?
        WHERE r.app_id = ? AND r.recommendationid = ?
        """,
        (model_name, model_name, DEFAULT_IRONY_MODEL, app_id, review_id),
    ).fetchone()
    if row is None:
        raise ValueError(f"Review {review_id} for app {app_id} was not found in SQLite.")
    if row[2] is None:
        raise ValueError(
            f"Review {review_id} has no saved classification for {model_name}. "
            f"Run analysis.py for app {app_id} first."
        )

    (
        review,
        playtime_minutes,
        label,
        p_negative,
        p_neutral,
        p_positive,
        score,
        irony_label,
        p_irony,
    ) = row
    print(f"Review ID: {review_id}")
    print(f"Sentiment: {label}")
    print(f"p_negative: {p_negative:.4f}")
    print(f"p_neutral:  {p_neutral:.4f}")
    print(f"p_positive: {p_positive:.4f}")
    print(f"Score (p_positive - p_negative): {score:.4f}")
    if irony_label is not None:
        print(f"Irony: {irony_label} (p_irony: {p_irony:.4f})")
    else:
        print(
            "Irony model: not run (only English reviews with a positive/negative "
            "sentiment-recommendation conflict are checked)."
        )
    if playtime_minutes is not None:
        print(f"Playtime at review: {playtime_minutes / 60:.2f} h")
    print("\nReview text:\n")
    print(review)


def main():
    parser = argparse.ArgumentParser(
        description="Analyze review sentiment by the reviewer's playtime."
    )
    parser.add_argument("--app-id", type=int, required=True)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--language", default="english", help="Steam language filter, or 'all'.")
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument(
        "--review-id",
        type=int,
        help="Show the saved classification for a Steam recommendation ID.",
    )
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be greater than zero.")

    with sqlite3.connect(base.DB_PATH) as connection:
        ensure_schema(connection)
        if args.review_id is not None:
            show_review(connection, args.app_id, args.review_id, args.model)
            return

        analyze_reviews(
            connection,
            args.app_id,
            args.language,
            args.model,
            args.batch_size,
        )
        analyze_conflicting_reviews(
            connection,
            args.app_id,
            args.model,
            DEFAULT_IRONY_MODEL,
            args.batch_size,
        )
        analyze_emotions(
            connection,
            args.app_id,
            DEFAULT_EMOTION_MODEL,
            args.batch_size,
        )
        export_review_results(
            connection, args.app_id, args.model, args.language
        )
        reviews = load_reviews(
            connection, args.app_id, args.model, args.language
        )
        playtime = save_playtime_aggregates(
            connection, args.app_id, args.model, reviews
        )
        emotion_aggregates = save_playtime_emotions(
            connection, args.app_id, DEFAULT_EMOTION_MODEL
        )
        write_report(args.app_id, playtime)
        if not emotion_aggregates.empty:
            write_emotion_report(args.app_id, emotion_aggregates)
        else:
            print("No emotion/playtime data available for the emotion heatmap.")
        print(
            f"Analyzed {len(reviews)} reviews across {len(playtime)} playtime groups."
        )


if __name__ == "__main__":
    main()
