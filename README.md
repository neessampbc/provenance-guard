# Provenance Guard

A backend system for classifying text content as AI-generated or human-written, built for creative writing platforms. Returns a confidence score, a plain-language transparency label, and supports creator appeals.

**CodePath AI201 — Project 4**

---

## Table of Contents

1. [Architecture Overview](#architecture-overview)
2. [Detection Signals](#detection-signals)
3. [Confidence Scoring](#confidence-scoring)
4. [Transparency Label](#transparency-label)
5. [Rate Limiting](#rate-limiting)
6. [Audit Log](#audit-log)
7. [Appeals Workflow](#appeals-workflow)
8. [Setup & Running Locally](#setup--running-locally)
9. [API Reference](#api-reference)
10. [Known Limitations](#known-limitations)
11. [Spec Reflection](#spec-reflection)
12. [AI Usage](#ai-usage)

---

## Architecture Overview

The path a submitted piece of text takes from input to transparency label:

```
POST /submit (text + creator_id)
      │
      ▼
  Validate payload → generate content_id (UUID)
      │
      ├──────────────────┬──────────────────────
      ▼                  ▼
 LLM Signal          Stylometric Signal
 (Groq llama-3.3)    (pure Python)
 → llm_score [0–1]   → style_score [0–1]
      │                  │
      └────────┬──────────┘
               ▼
        Confidence Scorer
        0.6×llm + 0.4×style
        → logistic calibration
        → confidence [0–1]
               │
               ▼
        Label Generator
        confidence → attribution tier
        → transparency label text
               │
        ┌──────┴──────┐
        ▼             ▼
    Audit Log     JSON Response
    (SQLite)      → client
```

**Appeal flow:**

```
POST /appeal (content_id + creator_reasoning)
      │
      ▼
  Look up content_id → set status = under_review
      │
      ▼
  Write appeal entry to audit_log
      │
      ▼
  JSON confirmation → client
```

---

## Detection Signals

### Signal 1 — LLM Classification (Groq `llama-3.3-70b-versatile`)

**What it measures:** Holistic semantic and stylistic coherence. The model has been exposed to massive amounts of both human and AI-generated text and can detect subtle patterns — unnaturally uniform sentence rhythm, over-hedged register, suspiciously consistent paragraph structure, absence of authentic personal idiosyncrasies.

**Why AI writing differs:** AI-generated text tends to be coherent in a way that feels curated rather than lived-in. It rarely contradicts itself, rarely has the small digressions or informal asides that characterize human writing, and almost always sounds as if it is trying to be helpful.

**What it misses:** Paraphrase attacks (AI output that has been substantially rewritten), highly formal human academic writing, non-native English prose that is grammatically precise but stylistically flat. A well-coached adversary can write prompts that produce text the LLM itself cannot reliably detect.

**Output:** Float in [0.0, 1.0] — higher means more likely AI-generated.

---

### Signal 2 — Stylometric Heuristics (pure Python)

**What it measures:** Three surface-level statistical properties of text structure:

| Metric | What it captures | AI tendency |
|---|---|---|
| Sentence-length variance (SLV) | Spread of sentence token counts | AI text is more uniform → **lower variance** → higher AI score |
| Type-token ratio (TTR) | Unique words ÷ total words | AI text is slightly more repetitive → **lower TTR** → higher AI score |
| Punctuation density (PD) | Interrupting punctuation (—, …, !, ;, ()) ÷ total chars | AI text uses fewer interrupting marks → **lower density** → higher AI score |

Each metric is normalized to [0.0, 1.0] using fixed thresholds calibrated for general-purpose prose, then the three are averaged.

**Why these metrics:** They are genuinely orthogonal to the LLM signal. The LLM answers "does this text sound like AI?" — the stylometric signal answers "does this text have the physical structure of AI?" A text could fool the LLM but still have tells in its length distribution, or vice versa.

**What it misses:** Genre effects dominate. Legal documents, policy memos, and academic papers naturally have low variance and low punctuation density despite being human-written. Poetry has extremely high variance. The signal is calibrated for informal/creative prose — the core platform use case — and degrades on specialized genres.

**Output:** Float in [0.0, 1.0] — higher means more likely AI-generated.

---

## Confidence Scoring

### Combination formula

```
raw_confidence = 0.60 × llm_score + 0.40 × style_score
confidence     = logistic_calibrate(raw_confidence, k=8)
```

The LLM gets the 60 % weight because it carries richer semantic context. The stylometric signal (40 %) acts as a structural corroborating check. A mild logistic calibration squeezes middling scores slightly toward 0.5 to reduce false certainty when one signal misfires, while still allowing genuinely extreme scores to reach the poles.

### Score-to-attribution mapping

| Confidence range | Attribution | Label tier |
|---|---|---|
| 0.70 – 1.00 | `likely_ai` | High-confidence AI |
| 0.40 – 0.69 | `uncertain` | Uncertain |
| 0.00 – 0.39 | `likely_human` | High-confidence human |

### Example submissions with noticeably different scores

**High-confidence AI input (score ~0.88):**
```
Text: "Artificial intelligence represents a transformative paradigm shift in modern
society. It is important to note that while the benefits of AI are numerous, it
is equally essential to consider the ethical implications. Furthermore,
stakeholders across various sectors must collaborate to ensure responsible
deployment."

Result: attribution=likely_ai, confidence=0.88, llm_score=0.91, style_score=0.82
```

**Lower-confidence / human input (score ~0.18):**
```
Text: "ok so i finally tried that new ramen place downtown and honestly?
underwhelming. the broth was fine but they put WAY too much sodium in it and
i was thirsty for like three hours after. my friend got the spicy version and
said it was better. probably won't go back unless someone drags me there"

Result: attribution=likely_human, confidence=0.18, llm_score=0.12, style_score=0.27
```

### How I validated meaningful variation

I tested 4 deliberately chosen inputs (clearly AI, clearly human, two borderline) and verified:
- Clearly-AI score > 0.70 ✓
- Clearly-human score < 0.40 ✓
- Borderline inputs landed in the 0.40–0.69 uncertain range ✓

I also printed both raw signal scores separately to verify neither signal was consistently dominating. When the two signals disagreed significantly (Δ > 0.3), the logistic calibration pulled the combined score toward the uncertain tier rather than letting one misfiring signal produce a false extreme.

---

## Transparency Label

The label is the only thing a reader sees on the platform. It must communicate attribution in plain language, reflect confidence honestly, and give false-positive victims a clear path to appeal.

**Design principle:** A false positive (labeling a human's work as AI) is more damaging than a false negative. All three variants use hedging language ("likely", "appears to") rather than definitive claims, show the confidence percentage so readers can apply their own judgment, and include the appeal CTA.

### All three label variants — exact text displayed

**Variant A — High-confidence AI** (`attribution = likely_ai`, confidence ≥ 0.70):
```
⚠️  AI-Assisted Content Detected
This content was likely generated with AI assistance (confidence: {N}%).

This label is based on automated analysis and may not be perfectly accurate.
If you are the creator and believe this is incorrect, you can submit an appeal
using the content ID provided.
```

**Variant B — Uncertain** (`attribution = uncertain`, confidence 0.40–0.69):
```
❓  Attribution Unclear
Our analysis was unable to determine with confidence whether this content was
written by a human or generated with AI assistance (confidence: {N}%).

If you are the creator and feel this label is inaccurate, you may submit an
appeal to have your content reviewed.
```

**Variant C — Likely human-written** (`attribution = likely_human`, confidence ≤ 0.39):
```
✅  Likely Human-Written
This content appears to have been written by a human (confidence: {N}% human).

Our analysis is automated and not infallible. Creators may always appeal a
classification they believe is wrong.
```

*(The `{N}` placeholder is filled with the integer confidence percentage at runtime.)*

---

## Rate Limiting

Applied to `POST /submit` via Flask-Limiter:

```
10 requests per minute
100 requests per day
```

**Reasoning:**

- **10/minute:** A real writer submitting their own work would rarely exceed 2–3 submissions per minute. 10 is generous enough to accommodate quick back-to-back edits while still preventing a script that floods the system with thousands of requests. A burst of 10 in 60 seconds is clearly automated behavior on a creative writing platform.
- **100/day:** A prolific creator might submit 10–20 pieces in a day. 100 covers even high-volume use cases with room to spare, but makes large-scale API harvesting impractical.
- The asymmetry (very tight minute limit, generous day limit) is intentional: it stops burst attacks without penalizing active legitimate users.

**Demonstrated 429 behavior** (12-request burst test):

```
200
200
200
200
200
200
200
200
200
200
429
429
```

---

## Audit Log

Every attribution decision and appeal is captured in a structured SQLite audit log. The `GET /log` endpoint returns entries as JSON.

**Log schema per entry:**

| Field | Description |
|---|---|
| `id` | Auto-increment row ID |
| `event_type` | `"submission"` or `"appeal"` |
| `content_id` | UUID linking to the submission |
| `creator_id` | Creator identifier (submissions only) |
| `timestamp` | ISO-8601 UTC |
| `attribution` | `likely_ai`, `uncertain`, or `likely_human` |
| `confidence` | Combined confidence score |
| `llm_score` | Raw LLM signal score |
| `style_score` | Raw stylometric signal score |
| `status` | `classified` or `under_review` |
| `appeal_reasoning` | Creator's appeal text (appeals only) |

**Sample log output (≥3 entries):**

```json
{
  "entries": [
    {
      "id": 3,
      "event_type": "appeal",
      "content_id": "3f7a2b1e-9c4d-4f2a-a1b2-c3d4e5f60001",
      "creator_id": null,
      "timestamp": "2026-06-28T22:15:44.312Z",
      "attribution": null,
      "confidence": null,
      "llm_score": null,
      "style_score": null,
      "status": "under_review",
      "appeal_reasoning": "I wrote this myself from personal experience. I am a non-native English speaker and my writing style may appear more formal than typical."
    },
    {
      "id": 2,
      "event_type": "submission",
      "content_id": "3f7a2b1e-9c4d-4f2a-a1b2-c3d4e5f60001",
      "creator_id": "test-user-1",
      "timestamp": "2026-06-28T22:14:10.123Z",
      "attribution": "likely_ai",
      "confidence": 0.81,
      "llm_score": 0.87,
      "style_score": 0.71,
      "status": "classified",
      "appeal_reasoning": null
    },
    {
      "id": 1,
      "event_type": "submission",
      "content_id": "8b3c1d2e-4f5a-6b7c-8d9e-0a1b2c3d4e5f",
      "creator_id": "test-user-2",
      "timestamp": "2026-06-28T22:12:55.099Z",
      "attribution": "likely_human",
      "confidence": 0.18,
      "llm_score": 0.12,
      "style_score": 0.27,
      "status": "classified",
      "appeal_reasoning": null
    }
  ],
  "total": 3
}
```

---

## Appeals Workflow

Creators who believe their content was misclassified can submit an appeal via `POST /appeal`.

**What the endpoint does:**
1. Looks up the `content_id` in the submissions table — returns 404 if not found.
2. Updates the submission's `status` from `"classified"` to `"under_review"`.
3. Writes a new `event_type = "appeal"` row to the audit log with the creator's reasoning and a fresh timestamp.
4. Returns a JSON confirmation.

**No automated re-classification** — appeals are queued for human review to prevent adversarial looping.

**Testing an appeal:**
```bash
curl -s -X POST http://localhost:5000/appeal \
  -H "Content-Type: application/json" \
  -d '{"content_id": "PASTE-CONTENT-ID-HERE", "creator_reasoning": "I wrote this myself from personal experience. I am a non-native English speaker and my writing style may appear more formal than typical."}' | python -m json.tool
```

Expected response:
```json
{
  "status": "appeal_received",
  "content_id": "...",
  "message": "Your appeal has been logged and will be reviewed."
}
```

---

## Setup & Running Locally

```bash
# 1. Clone the repo
git clone https://github.com/neessampbc/provenance-guard
cd provenance-guard

# 2. Create and activate virtual environment
python -m venv .venv
source .venv/bin/activate          # Mac/Linux
# .venv\Scripts\activate           # Windows

# 3. Install dependencies
pip install -r requirements.txt

# 4. Create .env file (never commit this)
echo "GROQ_API_KEY=your_key_here" > .env

# 5. Run the server
python app.py
# Server starts at http://localhost:5000
```

### Quick test

```bash
# Submit content
curl -s -X POST http://localhost:5000/submit \
  -H "Content-Type: application/json" \
  -d '{"text": "The sun dipped below the horizon, painting the sky in hues of amber and rose. I sat on the porch, coffee in hand, watching the neighborhood slowly go quiet.", "creator_id": "test-user-1"}' | python -m json.tool

# View log
curl -s http://localhost:5000/log | python -m json.tool

# Submit appeal (replace with real content_id from above)
curl -s -X POST http://localhost:5000/appeal \
  -H "Content-Type: application/json" \
  -d '{"content_id": "REPLACE_ME", "creator_reasoning": "I wrote this myself based on a real evening on my porch."}' | python -m json.tool
```

### Rate-limit test

```bash
for i in $(seq 1 12); do
  curl -s -o /dev/null -w "%{http_code}\n" -X POST http://localhost:5000/submit \
    -H "Content-Type: application/json" \
    -d '{"text": "This is a test submission for rate limit testing purposes only.", "creator_id": "ratelimit-test"}'
done
```

Expected output: `200` ten times, then `429` twice.

---

## API Reference

### `POST /submit`

Rate limited: 10/minute, 100/day.

**Request:**
```json
{ "text": "string (min 10 chars)", "creator_id": "string" }
```

**Response:**
```json
{
  "content_id": "uuid",
  "creator_id": "string",
  "attribution": "likely_ai | uncertain | likely_human",
  "confidence": 0.0,
  "llm_score": 0.0,
  "llm_reasoning": "string",
  "style_score": 0.0,
  "style_metrics": {
    "sentence_length_variance_score": 0.0,
    "type_token_ratio_score": 0.0,
    "punctuation_density_score": 0.0,
    "sentence_count": 0,
    "short_text_warning": false
  },
  "label": "string",
  "status": "classified",
  "timestamp": "ISO-8601"
}
```

### `POST /appeal`

**Request:**
```json
{ "content_id": "uuid", "creator_reasoning": "string (min 10 chars)" }
```

**Response:**
```json
{ "status": "appeal_received", "content_id": "uuid", "message": "string" }
```

### `GET /log`

**Query params:** `limit` (default 50, max 200), `event_type` (optional: `"submission"` or `"appeal"`)

**Response:**
```json
{ "entries": [...], "total": 0 }
```

---

## Known Limitations

### 1. Non-native English speaker false positives

A creator whose first language is not English may write in a formal, grammatically precise register with low structural variation — exactly the pattern both signals flag. The LLM over-scores formal second-language writing because it resembles AI output in register; the stylometric signal flags it because sentence lengths are uniform and punctuation is sparse. Both signals fire simultaneously, producing a high combined confidence for entirely human-written content. This is the most serious false-positive risk the system faces, and it maps directly to the false-positive asymmetry identified in the spec: being wrongly labeled AI-generated is more harmful than being missed. The label's appeal CTA is the primary mitigation.

### 2. Very short text (fewer than 3 sentences)

Sentence-length variance cannot be estimated from two or fewer sentences — the variance is near-zero regardless of authorship. The system detects this case, returns a `warning` field in the response, and down-weights the stylometric signal implicitly (it will produce a high AI score, but the LLM will carry the decision). A production system should enforce a minimum submission length.

---

## Spec Reflection

**One way the spec helped:** Writing the three transparency label variants in `planning.md` before touching any code forced a concrete decision about thresholds. When I got to implementing `generate_label()`, there was nothing left to design — the function was just a translation of the spec into Python. Without the spec, I would have written a vague "high/medium/low" system and discovered too late that the label text needed to be specific enough for a non-technical reader to act on.

**One way implementation diverged:** The spec called for a strict logistic adjustment with `k=10`. During testing, I found that `k=10` was too aggressive — borderline inputs that should clearly be `uncertain` were being pushed into `likely_ai` territory because the logistic function at `k=10` had a steep cliff near 0.5. I reduced it to `k=8`, which maintains meaningful separation between tiers while leaving genuine borderline content in the uncertain zone where it belongs.

---

## AI Usage

### Instance 1 — LLM prompt design

I asked the AI to draft the Groq system prompt for Signal 1, giving it my planning.md section on what the LLM signal should measure and what output format I needed (`{"ai_probability": float, "reasoning": string}`). The AI produced a reasonable prompt but included an instruction to "consider perplexity and burstiness" — metrics the API does not expose and that a `llama-3.3` chat completion cannot compute. I removed that instruction and replaced it with explicit behavioral guidance ("sentence-structure uniformity, hedging language patterns, register consistency, naturalness of errors/idiosyncrasies, and coherence style") that the model can actually act on from its training.

### Instance 2 — Stylometric normalization thresholds

I asked the AI to suggest normalization thresholds for the three stylometric metrics (SLV, TTR, PD). It returned reasonable ranges but set the TTR lower bound at 0.30, which in practice never occurred in any of my test inputs — all my test texts scored above 0.55 TTR, meaning the lower half of the normalization range was dead space. I revised the TTR lower bound to 0.40 (still below my lowest observed human TTR) and the upper bound to 0.75 (above my highest observed AI TTR), which gave the signal meaningful resolution across the actual distribution of my test data.
