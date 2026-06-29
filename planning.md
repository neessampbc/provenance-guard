# Provenance Guard — Planning Document

> Written before implementation, updated before any stretch features.

---

## Table of Contents

1. [Architecture Narrative](#architecture-narrative)
2. [Architecture Diagram](#architecture-diagram)
3. [Detection Signals](#detection-signals)
4. [Uncertainty Representation](#uncertainty-representation)
5. [Transparency Label Design](#transparency-label-design)
6. [Appeals Workflow](#appeals-workflow)
7. [Anticipated Edge Cases](#anticipated-edge-cases)
8. [API Surface](#api-surface)
9. [AI Tool Plan](#ai-tool-plan)

---

## Architecture Narrative

A creator submits a piece of text via `POST /submit`. The request carries `text` and `creator_id`. The submission endpoint first validates the payload, then passes the raw text in parallel to two independent detection signals:

1. **LLM signal** — the text is sent to Groq (`llama-3.3-70b-versatile`) with a structured prompt that asks the model to rate the probability the text was AI-generated and return a JSON score between 0 and 1.
2. **Stylometric signal** — a pure-Python function computes three measurable statistical properties of the text (sentence-length variance, type-token ratio, and punctuation density) and reduces them to a single score between 0 and 1 by comparing each metric against known AI/human thresholds.

The scoring layer receives both signal scores and produces a single calibrated confidence score using a weighted average (LLM: 60 %, stylometrics: 40 %). That score is then mapped to an attribution label (`likely_ai`, `uncertain`, or `likely_human`) and a human-readable transparency label string. The full result — content ID, attribution, confidence, both raw signal scores, transparency label — is written to the SQLite audit log and returned in the JSON response.

When a creator contests a decision they call `POST /appeal` with their `content_id` and a free-text `creator_reasoning`. The appeal endpoint updates the row's status to `under_review`, appends an appeal entry to the audit log, and returns a confirmation. No automated re-classification happens; a human reviewer would open `GET /log` and filter by `status = under_review`.

---

## Architecture Diagram

```
POST /submit
     │
     ▼
┌────────────────────────────────────┐
│        Submission Endpoint          │
│  - validate JSON (text, creator_id) │
│  - generate content_id (UUID)       │
└────────────┬───────────────────────┘
             │  raw text
     ┌───────┴────────┐
     ▼                ▼
┌─────────┐    ┌──────────────┐
│  LLM    │    │ Stylometric  │
│ Signal  │    │  Signal      │
│ (Groq)  │    │ (pure Python)│
│ → score │    │ → score      │
└────┬────┘    └──────┬───────┘
     │  llm_score     │ style_score
     └───────┬────────┘
             ▼
   ┌──────────────────┐
   │ Confidence Scorer │
   │  0.6*llm +        │
   │  0.4*style        │
   │  → confidence     │
   └────────┬─────────┘
            │
            ▼
   ┌──────────────────┐
   │  Label Generator  │
   │  confidence → text│
   └────────┬─────────┘
            │
     ┌──────┴───────┐
     ▼              ▼
┌─────────┐   ┌─────────────┐
│  Audit  │   │  JSON       │
│  Log    │   │  Response   │
│ (SQLite)│   │  to client  │
└─────────┘   └─────────────┘


Appeal flow:

POST /appeal  (content_id + creator_reasoning)
     │
     ▼
┌──────────────────────────┐
│  Appeal Endpoint          │
│  - look up content_id     │
│  - set status=under_review│
│  - write appeal log entry │
└────────────┬─────────────┘
             │
     ┌───────┴──────┐
     ▼              ▼
┌─────────┐   ┌─────────────┐
│  Audit  │   │  JSON        │
│  Log    │   │  Confirmation│
│ (SQLite)│   │  to client   │
└─────────┘   └─────────────┘
```

---

## Detection Signals

### Signal 1 — LLM Classification (Groq)

**What it measures:** Holistic semantic and stylistic coherence. The LLM has seen enormous amounts of both human and AI-generated text during training, so it can detect subtle patterns — uniform sentence structure, hedging language, over-formal register, suspiciously consistent paragraph rhythm — that individual heuristics cannot capture.

**Output format:** A float in [0.0, 1.0] where 0.0 = certainly human and 1.0 = certainly AI-generated. The prompt asks the model to return a single JSON object `{"ai_probability": <float>, "reasoning": "<string>"}`.

**What it misses:** The LLM can be fooled by heavy paraphrasing, adversarial prompting, or text that intentionally mimics AI writing conventions (e.g., academic papers). It also has no concept of the creator's identity or intent, so a non-native English speaker writing in formal register may be over-scored.

**Blind spot summary:** Paraphrase attacks; highly formal human academic writing; non-native English prose that is grammatically precise but stylistically flat.

---

### Signal 2 — Stylometric Heuristics (pure Python)

**What it measures:** Three statistical properties of surface-level text structure:

| Metric | What it captures | AI tendency |
|---|---|---|
| Sentence-length variance (SLV) | Spread of sentence lengths in tokens | AI text is more uniform → **low variance** |
| Type-token ratio (TTR) | Unique words ÷ total words | AI text is slightly more repetitive → **lower TTR** |
| Punctuation density (PD) | Punctuation characters ÷ total characters | AI text uses fewer interrupting punctuation marks (em-dashes, ellipses, parentheticals) → **lower density** |

Each metric is normalized to [0.0, 1.0] using thresholds derived from the signal's expected range, then the three are averaged to produce a single `style_score`.

**Output format:** A float in [0.0, 1.0] where high = more likely AI.

**What it misses:** Genre variation. Legal documents and policy memos are written by humans but naturally have low sentence-length variance and low punctuation density. Poetry is written by humans but has extremely high variance. The signal performs best on general-purpose prose (blog posts, short stories, personal essays) — the core use case — and degrades on specialized genres.

**Blind spot summary:** Genre-specific prose (legal, academic, poetry, code-heavy); very short submissions (< 3 sentences) where variance cannot be reliably estimated.

---

### Signal Combination

Both signals are independent by design: one is semantic (what the text says and how it reasons), the other is structural (how the text is physically organized). Their error modes are different, which means their combination is more informative than either alone.

Combined confidence = `0.6 × llm_score + 0.4 × style_score`

The LLM gets the higher weight because it carries richer semantic context. The stylometric signal acts as a corroborating structural check.

---

## Uncertainty Representation

### Threshold map

| Confidence range | Attribution | Label tier |
|---|---|---|
| 0.70 – 1.00 | `likely_ai` | High-confidence AI |
| 0.40 – 0.69 | `uncertain` | Uncertain |
| 0.00 – 0.39 | `likely_human` | High-confidence human |

### What 0.6 means

A score of 0.6 falls in the **uncertain** tier. It says: "both signals lean slightly toward AI, but neither is confident, and the structural signal may be picking up genre effects." The label will not assert AI origin; it will explicitly tell the reader that attribution is unclear and invite the creator to appeal if the label is wrong.

### Calibration approach

Rather than outputting the raw weighted average directly, the scoring function applies a mild logistic adjustment to reduce the probability of extreme scores from a single misfiring signal:

```
adjusted = 1 / (1 + exp(-10 * (raw - 0.5)))
```

This pulls middling scores slightly toward 0.5 and pushes genuinely extreme scores closer to the poles — reducing false certainty when one signal misbehaves.

### Testing validity

To validate meaningful variation, I'll submit 4 inputs (clearly AI, clearly human, two borderline) and assert that:
- Clearly AI score > 0.70
- Clearly human score < 0.40
- Borderline scores land in 0.40–0.69

---

## Transparency Label Design

The label is the only thing a reader sees. It must be in plain language, communicate the attribution, and reflect the confidence level honestly.

### False-positive asymmetry

Mislabeling a human writer's work as AI is significantly more damaging than the reverse (it implies dishonesty). The label design addresses this by:
1. Using "Likely" language rather than definitive claims at all confidence levels.
2. Displaying the confidence percentage explicitly so readers can apply their own judgment.
3. Providing the appeal CTA prominently on uncertain and AI-flagged labels.

---

### Label Variant A — High-confidence AI (confidence ≥ 0.70)

```
⚠️  AI-Assisted Content Detected
This content was likely generated with AI assistance
(confidence: {score}%).

This label is based on automated analysis and may not be
perfectly accurate. If you are the creator and believe
this is incorrect, you can submit an appeal using the
content ID provided.
```

---

### Label Variant B — Uncertain (confidence 0.40–0.69)

```
❓  Attribution Unclear
Our analysis was unable to determine with confidence
whether this content was written by a human or generated
with AI assistance (confidence: {score}%).

If you are the creator and feel this label is inaccurate,
you may submit an appeal to have your content reviewed.
```

---

### Label Variant C — High-confidence human (confidence ≤ 0.39)

```
✅  Likely Human-Written
This content appears to have been written by a human
(confidence: {score}% human).

Our analysis is automated and not infallible. Creators
may always appeal a classification they believe is wrong.
```

---

## Appeals Workflow

**Who can appeal:** Any creator who submitted content and received a content_id. No authentication beyond providing the correct content_id is required for this prototype (a production system would require JWT or session auth).

**What they provide:**
- `content_id` (string, required) — links back to the original classification
- `creator_reasoning` (string, required) — free text explaining why the label is wrong (min 10 chars enforced)

**What the system does on receipt:**
1. Looks up the content_id in the SQLite `submissions` table.
2. Sets `status = "under_review"` on the submission row.
3. Writes a new row to the `audit_log` table with `event_type = "appeal"`, the content_id, a timestamp, and the creator_reasoning.
4. Returns a JSON confirmation: `{"status": "appeal_received", "content_id": "...", "message": "Your appeal has been logged and will be reviewed."}`.

**What a human reviewer sees:** `GET /log` returns all log entries. A reviewer would filter by `event_type = "appeal"` or `status = "under_review"` to find contested items. Each entry includes the original classification alongside the creator's reasoning.

**No automated re-classification:** Appeals are intentionally queued for human review to prevent adversarial looping.

---

## Anticipated Edge Cases

### Edge case 1: Non-native English speaker writing formal prose

A creator whose first language is not English may naturally write in formal, grammatically correct sentences with low structural variation — exactly the pattern the stylometric signal flags as AI-generated. The LLM may also over-score it because formal second-language writing resembles AI output in register.

**Why the system handles it poorly:** Both signals may simultaneously fire, producing a high combined confidence despite the content being entirely human-written. This is the worst false-positive scenario the system faces.

**Mitigation in the label:** The label at any confidence level includes the appeal CTA. The README's known-limitations section calls this out explicitly.

---

### Edge case 2: Very short text (< 3 sentences)

Stylometric heuristics require a minimum number of sentences to compute variance reliably. A two-sentence submission gives a sentence-length variance of near-zero regardless of whether it was written by a human or AI — because there simply aren't enough data points.

**Why the system handles it poorly:** The stylometric signal will artificially inflate the AI probability for short submissions. The LLM signal will carry all the weight, but it may also be uncertain given limited context.

**Mitigation:** The system will add a minimum-length check and include a `"warning": "Submission too short for reliable stylometric analysis"` field in the response when fewer than 3 sentences are detected.

---

### Edge case 3: Heavily edited AI output

A creator who generates text with AI but then substantially rewrites it may produce text that scores in the uncertain range. This is not a bug — it reflects the genuine difficulty of attributing collaborative human-AI work — but it means the label will be uncertain even for content that started as AI-generated.

---

## API Surface

| Method | Route | Description |
|---|---|---|
| POST | `/submit` | Submit text for attribution analysis |
| POST | `/appeal` | Contest a classification |
| GET | `/log` | Return recent audit log entries |

### `POST /submit`

**Request body:**
```json
{
  "text": "string (required, min 10 chars)",
  "creator_id": "string (required)"
}
```

**Response:**
```json
{
  "content_id": "uuid",
  "creator_id": "string",
  "attribution": "likely_ai | uncertain | likely_human",
  "confidence": 0.0,
  "llm_score": 0.0,
  "style_score": 0.0,
  "label": "string (transparency label text)",
  "status": "classified",
  "timestamp": "ISO-8601"
}
```

### `POST /appeal`

**Request body:**
```json
{
  "content_id": "uuid (required)",
  "creator_reasoning": "string (required, min 10 chars)"
}
```

**Response:**
```json
{
  "status": "appeal_received",
  "content_id": "uuid",
  "message": "Your appeal has been logged and will be reviewed."
}
```

### `GET /log`

**Query params (optional):** `limit` (default 50), `event_type` (filter by "submission" | "appeal")

**Response:**
```json
{
  "entries": [ ... ],
  "total": 0
}
```

---

## AI Tool Plan

### Milestone 3 — Submission endpoint + Signal 1

**Spec sections provided to AI:** Detection Signals (Signal 1 description), Architecture Diagram, API Surface (`POST /submit` contract).

**What I'll ask the AI to generate:**
1. Flask app skeleton with `POST /submit` route stub that validates JSON and returns hardcoded JSON.
2. `classify_with_llm(text)` function that calls Groq with a structured prompt and parses the JSON response into a float score.

**How I'll verify:**
- Call `classify_with_llm()` directly with 2–3 test strings before wiring it in.
- Check that the returned value is a float in [0.0, 1.0].
- Check that the `/submit` route returns JSON with the required fields including `content_id`.

---

### Milestone 4 — Signal 2 + confidence scoring

**Spec sections provided to AI:** Detection Signals (Signal 2 description, metrics table), Uncertainty Representation (threshold map, weighting formula, logistic adjustment), Architecture Diagram.

**What I'll ask the AI to generate:**
1. `classify_with_stylometrics(text)` function computing SLV, TTR, and PD and returning a float score.
2. `compute_confidence(llm_score, style_score)` function applying the weighted average and logistic adjustment.
3. `get_attribution(confidence)` function returning the tier string.

**How I'll verify:**
- Run all four test texts (clearly AI, clearly human, two borderline) through both signal functions and the confidence scorer.
- Assert clearly-AI score > 0.70, clearly-human score < 0.40.
- Print both raw signal scores to confirm neither signal is consistently dominating.

---

### Milestone 5 — Production layer

**Spec sections provided to AI:** Transparency Label Design (all three variants), Appeals Workflow (full section), Architecture Diagram.

**What I'll ask the AI to generate:**
1. `generate_label(attribution, confidence)` function returning the full label text string for all three variants.
2. `POST /appeal` endpoint matching the API surface spec exactly.
3. Flask-Limiter setup with `storage_uri="memory://"` applied to `/submit`.

**How I'll verify:**
- Call `generate_label()` with confidence 0.8, 0.55, and 0.2 and confirm three distinct label texts.
- Submit an appeal with a known content_id and call `GET /log` to verify status updated to `under_review`.
- Run the 12-request rate-limit shell test and confirm 429 responses after the 10th.
