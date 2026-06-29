"""
Provenance Guard — Flask backend
AI content attribution classifier for creative writing platforms.
"""

import os
import uuid
import sqlite3
import math
import re
import string
import json
from datetime import datetime, timezone

from flask import Flask, request, jsonify
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from groq import Groq
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)

# ---------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------
DB_PATH = os.path.join(os.path.dirname(__file__), "provenance.db")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS submissions (
                content_id   TEXT PRIMARY KEY,
                creator_id   TEXT NOT NULL,
                text_snippet TEXT NOT NULL,
                attribution  TEXT NOT NULL,
                confidence   REAL NOT NULL,
                llm_score    REAL NOT NULL,
                style_score  REAL NOT NULL,
                label        TEXT NOT NULL,
                status       TEXT NOT NULL DEFAULT 'classified',
                timestamp    TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type       TEXT NOT NULL,
                content_id       TEXT NOT NULL,
                creator_id       TEXT,
                timestamp        TEXT NOT NULL,
                attribution      TEXT,
                confidence       REAL,
                llm_score        REAL,
                style_score      REAL,
                status           TEXT,
                appeal_reasoning TEXT
            )
        """)
        conn.commit()


init_db()

# ---------------------------------------------------------------------------
# Groq client
# ---------------------------------------------------------------------------
groq_client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

# ---------------------------------------------------------------------------
# Signal 1 — LLM classification (Groq)
# ---------------------------------------------------------------------------
LLM_SYSTEM_PROMPT = """You are an expert forensic linguist specializing in distinguishing human-written text from AI-generated text.

Analyze the submitted text and return ONLY a JSON object with exactly two keys:
- "ai_probability": a float between 0.0 (certainly human) and 1.0 (certainly AI-generated)
- "reasoning": a one-sentence explanation of the most prominent indicator

Base your assessment on: sentence-structure uniformity, hedging language patterns, register consistency, naturalness of errors/idiosyncrasies, and coherence style.

Respond with valid JSON only. No markdown, no extra text."""

LLM_USER_TEMPLATE = 'Analyze this text for AI origin probability:\n\n"""\n{text}\n"""'


def classify_with_llm(text: str) -> tuple[float, str]:
    """
    Call Groq LLM to get an AI-probability score for the submitted text.
    Returns (ai_probability: float, reasoning: str).
    Falls back to 0.5 on any error so the pipeline can still run.
    """
    try:
        response = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": LLM_SYSTEM_PROMPT},
                {"role": "user", "content": LLM_USER_TEMPLATE.format(text=text[:3000])},
            ],
            temperature=0.1,
            max_tokens=150,
        )
        raw = response.choices[0].message.content.strip()
        # Strip markdown code fences if the model wraps output
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
        data = json.loads(raw)
        prob = float(data.get("ai_probability", 0.5))
        prob = max(0.0, min(1.0, prob))
        reasoning = str(data.get("reasoning", ""))
        return prob, reasoning
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("LLM signal failed: %s", exc)
        return 0.5, "LLM signal unavailable"


# ---------------------------------------------------------------------------
# Signal 2 — Stylometric heuristics (pure Python)
# ---------------------------------------------------------------------------

def _tokenize_sentences(text: str) -> list[str]:
    """Split text into sentences using simple heuristics."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    return [s for s in sentences if len(s.split()) >= 1]


def _sentence_length_variance_score(sentences: list[str]) -> float:
    """
    Low variance → more AI-like.
    Returns a score in [0.0, 1.0] where high = more AI.
    We normalize: variance < 5 → 0.9 (very AI), variance > 60 → 0.1 (very human).
    """
    if len(sentences) < 2:
        return 0.5  # Not enough data; neutral
    lengths = [len(s.split()) for s in sentences]
    mean = sum(lengths) / len(lengths)
    variance = sum((l - mean) ** 2 for l in lengths) / len(lengths)
    # Map variance to AI score: low variance = high AI score
    # Clamp between 5 (very uniform) and 60 (very varied)
    clamped = max(5.0, min(60.0, variance))
    # Invert and normalize: variance=5 → 1.0, variance=60 → 0.0
    score = 1.0 - (clamped - 5.0) / 55.0
    return round(score, 4)


def _type_token_ratio_score(text: str) -> float:
    """
    Lower TTR → more repetitive → more AI-like.
    Returns a score in [0.0, 1.0] where high = more AI.
    TTR < 0.40 → 0.9 (very AI), TTR > 0.75 → 0.1 (very human).
    """
    words = re.findall(r"\b\w+\b", text.lower())
    if len(words) < 5:
        return 0.5
    ttr = len(set(words)) / len(words)
    # Map: TTR=0.40 → score=0.9, TTR=0.75 → score=0.1
    clamped = max(0.40, min(0.75, ttr))
    score = 1.0 - (clamped - 0.40) / 0.35
    return round(score, 4)


def _punctuation_density_score(text: str) -> float:
    """
    AI text uses fewer interrupting punctuation marks (em-dashes, ellipses,
    parentheticals, exclamation marks).
    Returns a score in [0.0, 1.0] where high = more AI.
    Low density → more AI.
    """
    interrupting = set("—–…()!;")
    if len(text) < 10:
        return 0.5
    density = sum(1 for ch in text if ch in interrupting) / len(text)
    # Map: density < 0.005 → 0.85 (AI), density > 0.04 → 0.15 (human)
    clamped = max(0.005, min(0.04, density))
    score = 1.0 - (clamped - 0.005) / 0.035
    return round(score, 4)


def classify_with_stylometrics(text: str) -> tuple[float, dict]:
    """
    Compute stylometric heuristics and return a combined AI probability score.
    Returns (style_score: float, metrics: dict).
    """
    sentences = _tokenize_sentences(text)
    slv = _sentence_length_variance_score(sentences)
    ttr = _type_token_ratio_score(text)
    pd_ = _punctuation_density_score(text)

    # Simple average of the three sub-signals
    style_score = round((slv + ttr + pd_) / 3.0, 4)

    short_warning = len(sentences) < 3

    return style_score, {
        "sentence_length_variance_score": slv,
        "type_token_ratio_score": ttr,
        "punctuation_density_score": pd_,
        "sentence_count": len(sentences),
        "short_text_warning": short_warning,
    }


# ---------------------------------------------------------------------------
# Confidence scoring
# ---------------------------------------------------------------------------
LLM_WEIGHT = 0.60
STYLE_WEIGHT = 0.40


def _logistic_adjust(raw: float) -> float:
    """
    Mild logistic squeeze: pulls middling scores toward 0.5 to reduce false
    certainty when one signal misfires, and pushes genuine extremes to poles.
    k=8 is moderate — it won't suppress real high/low signals.
    """
    k = 8.0
    return round(1.0 / (1.0 + math.exp(-k * (raw - 0.5))), 4)


def compute_confidence(llm_score: float, style_score: float) -> float:
    """Weighted combination with logistic calibration."""
    raw = LLM_WEIGHT * llm_score + STYLE_WEIGHT * style_score
    return _logistic_adjust(raw)


def get_attribution(confidence: float) -> str:
    if confidence >= 0.70:
        return "likely_ai"
    if confidence >= 0.40:
        return "uncertain"
    return "likely_human"


# ---------------------------------------------------------------------------
# Transparency label generation
# ---------------------------------------------------------------------------
def generate_label(attribution: str, confidence: float) -> str:
    pct = round(confidence * 100)
    if attribution == "likely_ai":
        return (
            f"⚠️  AI-Assisted Content Detected\n"
            f"This content was likely generated with AI assistance "
            f"(confidence: {pct}%).\n\n"
            f"This label is based on automated analysis and may not be perfectly "
            f"accurate. If you are the creator and believe this is incorrect, you "
            f"can submit an appeal using the content ID provided."
        )
    if attribution == "uncertain":
        return (
            f"❓  Attribution Unclear\n"
            f"Our analysis was unable to determine with confidence whether this "
            f"content was written by a human or generated with AI assistance "
            f"(confidence: {pct}%).\n\n"
            f"If you are the creator and feel this label is inaccurate, you may "
            f"submit an appeal to have your content reviewed."
        )
    # likely_human
    human_pct = round((1.0 - confidence) * 100)
    return (
        f"✅  Likely Human-Written\n"
        f"This content appears to have been written by a human "
        f"(confidence: {human_pct}% human).\n\n"
        f"Our analysis is automated and not infallible. Creators may always "
        f"appeal a classification they believe is wrong."
    )


# ---------------------------------------------------------------------------
# Audit log helpers
# ---------------------------------------------------------------------------
def write_submission_log(entry: dict):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO audit_log
              (event_type, content_id, creator_id, timestamp, attribution,
               confidence, llm_score, style_score, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "submission",
            entry["content_id"],
            entry["creator_id"],
            entry["timestamp"],
            entry["attribution"],
            entry["confidence"],
            entry["llm_score"],
            entry["style_score"],
            entry["status"],
        ))
        conn.commit()


def write_appeal_log(content_id: str, reasoning: str):
    ts = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute("""
            INSERT INTO audit_log
              (event_type, content_id, timestamp, status, appeal_reasoning)
            VALUES (?, ?, ?, ?, ?)
        """, ("appeal", content_id, ts, "under_review", reasoning))
        conn.commit()


def get_log_entries(limit: int = 50, event_type: str | None = None) -> list[dict]:
    with get_db() as conn:
        if event_type:
            rows = conn.execute(
                "SELECT * FROM audit_log WHERE event_type = ? ORDER BY id DESC LIMIT ?",
                (event_type, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/submit", methods=["POST"])
@limiter.limit("10 per minute;100 per day")
def submit():
    """
    POST /submit
    Body: {"text": "...", "creator_id": "..."}
    Returns the full attribution result and transparency label.
    """
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON"}), 400

    text = data.get("text", "").strip()
    creator_id = data.get("creator_id", "").strip()

    if not text or len(text) < 10:
        return jsonify({"error": "Field 'text' is required and must be at least 10 characters"}), 400
    if not creator_id:
        return jsonify({"error": "Field 'creator_id' is required"}), 400

    content_id = str(uuid.uuid4())
    timestamp = datetime.now(timezone.utc).isoformat()

    # Run both signals
    llm_score, llm_reasoning = classify_with_llm(text)
    style_score, style_metrics = classify_with_stylometrics(text)

    # Combine into confidence
    confidence = compute_confidence(llm_score, style_score)
    attribution = get_attribution(confidence)
    label = generate_label(attribution, confidence)

    # Persist submission
    with get_db() as conn:
        conn.execute("""
            INSERT INTO submissions
              (content_id, creator_id, text_snippet, attribution, confidence,
               llm_score, style_score, label, status, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            content_id,
            creator_id,
            text[:500],
            attribution,
            confidence,
            llm_score,
            style_score,
            label,
            "classified",
            timestamp,
        ))
        conn.commit()

    write_submission_log({
        "content_id": content_id,
        "creator_id": creator_id,
        "timestamp": timestamp,
        "attribution": attribution,
        "confidence": confidence,
        "llm_score": llm_score,
        "style_score": style_score,
        "status": "classified",
    })

    response = {
        "content_id": content_id,
        "creator_id": creator_id,
        "attribution": attribution,
        "confidence": confidence,
        "llm_score": llm_score,
        "llm_reasoning": llm_reasoning,
        "style_score": style_score,
        "style_metrics": style_metrics,
        "label": label,
        "status": "classified",
        "timestamp": timestamp,
    }

    if style_metrics.get("short_text_warning"):
        response["warning"] = "Submission too short for reliable stylometric analysis (fewer than 3 sentences detected)"

    return jsonify(response), 200


@app.route("/appeal", methods=["POST"])
def appeal():
    """
    POST /appeal
    Body: {"content_id": "...", "creator_reasoning": "..."}
    Updates content status to under_review and logs the appeal.
    """
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body must be JSON"}), 400

    content_id = data.get("content_id", "").strip()
    reasoning = data.get("creator_reasoning", "").strip()

    if not content_id:
        return jsonify({"error": "Field 'content_id' is required"}), 400
    if not reasoning or len(reasoning) < 10:
        return jsonify({"error": "Field 'creator_reasoning' is required and must be at least 10 characters"}), 400

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM submissions WHERE content_id = ?", (content_id,)
        ).fetchone()

        if not row:
            return jsonify({"error": f"No submission found with content_id '{content_id}'"}), 404

        conn.execute(
            "UPDATE submissions SET status = 'under_review' WHERE content_id = ?",
            (content_id,),
        )
        conn.commit()

    write_appeal_log(content_id, reasoning)

    return jsonify({
        "status": "appeal_received",
        "content_id": content_id,
        "message": "Your appeal has been logged and will be reviewed.",
    }), 200


@app.route("/log", methods=["GET"])
def log():
    """
    GET /log
    Query params: limit (default 50), event_type (optional filter)
    Returns recent audit log entries.
    """
    try:
        limit = int(request.args.get("limit", 50))
        limit = max(1, min(200, limit))
    except ValueError:
        limit = 50

    event_type = request.args.get("event_type") or None
    entries = get_log_entries(limit=limit, event_type=event_type)

    return jsonify({"entries": entries, "total": len(entries)}), 200


@app.errorhandler(429)
def rate_limit_exceeded(e):
    return jsonify({
        "error": "Rate limit exceeded",
        "message": str(e.description),
        "retry_after": "Please wait before submitting again.",
    }), 429


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    app.run(debug=True, port=5000)
