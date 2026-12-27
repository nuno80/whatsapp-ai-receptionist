# Project context — WhatsApp AI Receptionist

## What it does

**WhatsApp AI Receptionist** is a lightweight Python/FastAPI service that acts as the WhatsApp receptionist ("Giulia") for **B&B Roma**, backed by the [bnb-roma](https://github.com/nuno80/bnb-roma) Next.js + Neon Postgres + Stripe backend.

Guests message on WhatsApp; the bot:

1. **Detects language from message 1** (IT/EN/ES/FR/DE) and answers questions using `knowledge/{lang}.txt`.
2. **Checks real-time availability & quotes** against `bnb-roma` (`GET /api/availability`, `POST /api/internal/quote`) so prices, cleaning fees, city tax, long-stay discounts (≥7 nights), and 30% deposits match the website identically.
3. **Sends Stripe Checkout links directly in chat** via `POST /api/internal/bookings` (`payMode: "stripe" | "deposit"`), with instant confirmation once paid.
4. **Receives Stripe confirmation/conflict events** from `bnb-roma` on `POST /internal/booking-event`, confirming WhatsApp guests and notifying hosts (Maria & Armando) for both WhatsApp and Web bookings.
5. **Routes exceptions to hosts (`host_handoff`)**: cancellations, date modifications (with Postgres booking lookup by phone + 7-day policy reminder), and friends/military conventions notify Maria & Armando on WhatsApp.
6. **Sends 48h check-in reminders** via `POST /internal/send-reminders`, querying due bookings from `bnb-roma` Postgres and calling `mark-sent` to prevent double sends.
7. **Transcribes voice notes** via OpenAI Whisper.

### High-level message flow

```text
WhatsApp message
    → FastAPI /webhook (HMAC-SHA256 signature check)
    → optional audio transcription (Whisper)
    → host-only RESET (scoped to requester's chat state)
    → per-phone lock (msg_lock:*)
    → first-message language detection + knowledge/{lang}.txt
    → live free ranges from bnb-roma (GET /api/availability)
    → LLM reply + embedded single-line JSON intent
    → intent routing:
        • booking_preview  → bnb-roma /api/internal/quote → localized recap (100% vs 30%)
        • booking_checkout → bnb-roma /api/internal/bookings → Stripe Checkout link in chat
        • host_handoff     → optional phone lookup + policy reminder + notify Maria & Armando
    → reply via WhatsApp Cloud API
```

### HTTP endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/` | Public | Health check |
| `GET` | `/webhook` | `WHATSAPP_VERIFY_TOKEN` | Meta WhatsApp webhook verification |
| `POST` | `/webhook` | `X-Hub-Signature-256` | Incoming WhatsApp messages |
| `POST` | `/internal/booking-event` | `X-Internal-Secret` | Stripe `confirmed` / `conflict_refunded` callback from `bnb-roma` |
| `POST` | `/internal/send-reminders` | `X-Internal-Secret` | Dispatch 48h multilingual reminders from `bnb-roma` Postgres |
| `POST` | `/internal/reset-guest` | `X-Internal-Secret` | Flush `history:*`, `guest_lang:*`, `pending_preview:*` for a phone |

### Stack

- **Runtime:** Python 3.11+, FastAPI, Uvicorn (deployed on Render)
- **AI:** Anthropic Claude or OpenAI-compatible provider (Groq / NVIDIA NIM) via `core/ai.py`
- **Backend integration:** `core/bnb_api.py` (`httpx.AsyncClient` → `bnb-roma` on Vercel + Neon Postgres)
- **Messaging:** WhatsApp Cloud API (Meta Graph API v22.0)
- **State:** Single shared Redis client (`core/history.py`) for `history:*`, `guest_lang:*`, `msg_lock:*`, `pending_preview:*`; in-memory fallback for local dev/tests
- **Voice:** OpenAI Whisper (`core/transcribe.py`)

---

## Directory and file guide

### `core/` — application heart

| File | Role |
|---|---|
| `main.py` | FastAPI app: Meta webhook, message lock, intent routing (`booking_preview`, `booking_checkout`, `host_handoff`), `/internal/booking-event`, `/internal/send-reminders`, `/internal/reset-guest` |
| `bnb_api.py` | Async `httpx` client for `bnb-roma` (`/api/availability`, `/api/internal/quote`, `/api/internal/bookings`, `/api/internal/reminders/*`) + `compute_free_ranges`, `format_date_long`, `format_eur` |
| `ai.py` | LLM client, first-message `detect_language`, system prompt builder, regex JSON intent extraction |
| `history.py` | Single shared Redis client (`get_redis_client`) + per-phone conversation history (`RedisHistory` / `InMemoryHistory`) |
| `whatsapp.py` | WhatsApp Cloud API client (`send_text`, `download_media`) + webhook HMAC validation |
| `transcribe.py` | Audio → text via Whisper |
| `phone.py` | E.164 phone normalization (matches `bnb-roma` normalization) |

### `config/`

| File | Role |
|---|---|
| `loader.py` | Loads `config.yaml` with recursive `${ENV_VAR}` substitution |

### `reminders/`

| File | Role |
|---|---|
| `scheduler.py` | Queries `bnb-roma` `/api/internal/reminders/due`, sends localized IT/EN/ES/FR/DE reminders, marks sent via `/api/internal/reminders/{id}/mark-sent` |

### `knowledge/`

Free-text B&B knowledge base in 5 languages (`it.txt`, `en.txt`, `es.txt`, `fr.txt`, `de.txt`) including room info, directions, check-in/check-out (15:00 / 10:00), cancellation policy (7 days), and friends/conventions note.

### `tests/`

Run: `pytest tests/ -v`

- `test_bnb_api.py` — `bnb-roma` HTTP client, free-range calculation, date/currency formatters
- `test_main.py` — webhook, first-message language detection, `booking_preview`, `booking_checkout`, `host_handoff`, `/internal/booking-event`, `/internal/send-reminders`, fail-closed `403` security
- `test_ai.py`, `test_ai_stay.py` — `detect_language`, prompt instructions, intent extraction, knowledge coverage
- `test_reminders.py` — 5-language Postgres reminders & idempotent `mark_reminder_sent`
- `test_config.py`, `test_history.py`, `test_phone.py`, `test_whatsapp.py`
