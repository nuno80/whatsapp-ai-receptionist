<h1 align="center">WhatsApp AI Receptionist for B&B Roma</h1>

**Your guests are messaging you on WhatsApp anyway. This bot answers them.**

A lightweight FastAPI WhatsApp AI receptionist for **B&B Roma**, connected over HTTP to the [bnb-roma](https://github.com/nuno80/bnb-roma) backend (Vercel + Neon Postgres + Stripe). It answers guest questions in 5 languages (IT/EN/ES/FR/DE) from the very first message, reads live availability and exact pricing from `bnb-roma`, sends instant Stripe Checkout links (100% or 30% deposit) directly inside WhatsApp chat, routes cancellations/modifications/friends & conventions to the hosts (Maria & Armando), and dispatches 48h check-in reminders backed by Postgres.

![Python](https://img.shields.io/badge/Python-3.11+-blue)
![Tests](https://github.com/nuno80/whatsapp-ai-receptionist/actions/workflows/tests.yml/badge.svg)
![License](https://img.shields.io/badge/license-MIT-green)

---

## What it does

| Capability | How |
|---|---|
| **Conversational receptionist** | Natural language via WhatsApp (Anthropic Claude, Groq/Llama, or NVIDIA NIM) |
| **First-message multi-language** | Detects IT, EN, ES, FR, DE immediately on the first message and loads `knowledge/{lang}.txt` |
| **Single source of truth** | Reads availability (`GET /api/availability`) and exact quotes (`POST /api/internal/quote`) from `bnb-roma` |
| **Instant Stripe Checkout in chat** | Calls `POST /api/internal/bookings` (`stripe` 100% or `deposit` 30%) and sends the Stripe URL directly in WhatsApp |
| **Booking confirmation webhook** | `POST /internal/booking-event` confirms WhatsApp guests and notifies Maria & Armando for both WhatsApp and Web bookings |
| **Assisted host handoff** | Cancellations, date modifications (with Postgres lookup by phone + 7-day policy reminder), and friends/military conventions notify Maria & Armando |
| **48h check-in reminders** | `POST /internal/send-reminders` fetches due bookings from `bnb-roma` Postgres, sends multilingual WhatsApp reminders, and calls `mark-sent` |
| **Voice messages** | Audio transcribed via OpenAI Whisper (auto-detecting language when unknown) |
| **Minimal Redis state** | Single shared Redis client for `history:*`, `guest_lang:*`, `msg_lock:*`, and `pending_preview:*` (with in-memory fallback for local dev) |

---

## Architecture

```text
Guest sends WhatsApp message
        │
        ▼
┌──────────────────────┐
│ FastAPI /webhook     │ ◄── validates Meta HMAC-SHA256 signature
└──────────┬───────────┘
           │ detects language (IT/EN/ES/FR/DE) + loads knowledge/{lang}.txt
           │ fetches free ranges from bnb-roma (GET /api/availability)
           ▼
┌──────────────────────┐
│ LLM AI (core/ai.py)  │ ──► emits booking_preview | booking_checkout | host_handoff
└──────────┬───────────┘
           │
     ┌─────┴──────────────────────────┐
     ▼                                ▼
bnb-roma API (core/bnb_api.py)    Host Handoff (Maria & Armando)
• POST /api/internal/quote        • cancellations / modifications
• POST /api/internal/bookings     • friends / military conventions
  └─► Stripe Checkout link in chat
           │
           │ guest pays on Stripe
           ▼
bnb-roma Stripe webhook ──► POST /internal/booking-event
                            ├─► confirms WhatsApp guest
                            └─► notifies Maria & Armando (WhatsApp & Web)
```

---

## HTTP Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/` | Public | Health check (`{"status": "ok"}`) |
| `GET` | `/webhook` | `WHATSAPP_VERIFY_TOKEN` | Meta webhook verification |
| `POST` | `/webhook` | `X-Hub-Signature-256` | Incoming WhatsApp messages (text + audio) |
| `POST` | `/internal/booking-event` | `X-Internal-Secret` | Stripe `confirmed` / `conflict_refunded` notifications from `bnb-roma` |
| `POST` | `/internal/send-reminders` | `X-Internal-Secret` | Trigger 48h multilingual check-in reminders from `bnb-roma` Postgres |
| `POST` | `/internal/reset-guest` | `X-Internal-Secret` | Clear chat history, language, and pending preview for a phone number |

---

## Quick start

### 1. Clone and install

```bash
git clone https://github.com/nuno80/whatsapp-ai-receptionist.git
cd whatsapp-ai-receptionist
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure environment

```bash
cp .env.example .env
```

Required variables:
- **WhatsApp Cloud API (Meta):** `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`
- **Backend `bnb-roma`:** `BNB_API_URL` (e.g. `https://bnb-roma.vercel.app`), `INTERNAL_SECRET` (shared with `bnb-roma`)
- **LLM provider (choose one):**
  - Anthropic (default): `LLM_PROVIDER=anthropic` + `ANTHROPIC_API_KEY`
  - Groq / NVIDIA NIM: `LLM_PROVIDER=nvidia` + `LLM_BASE_URL` + `LLM_API_KEY` (or `NVIDIA_API_KEY`)
- **Redis (production):** `REDIS_URL` (degrades to in-memory locally)
- **Optional voice notes:** `OPENAI_API_KEY` (Whisper)

### 3. Configuration (`config.yaml`)

```yaml
client:
  name: "B&B Roma"
  timezone: "Europe/Rome"

modules:
  booking: true
  reminders: true

whatsapp:
  phone_number_id: "${WHATSAPP_PHONE_NUMBER_ID}"
  verify_token: "${WHATSAPP_VERIFY_TOKEN}"

bot_persona:
  name: "Giulia"
  tone: "cordiale-professionale"
  declares_as_ai: true

hosts:
  - phone: "+39 3392937505"
    name: "Maria"
  - phone: "+39 3666820068"
    name: "Armando"

booking:
  max_guests: 2
  checkin_time: "15:00"
  checkout_time: "10:00"
  cancellation_policy:
    free_cancellation_days_before: 7

reminders:
  hours_before: 48
```

### 4. Run locally & test

```bash
uvicorn core.main:app --reload
pytest tests/ -v
```

---

## Deployment

Production runs on **Render** with Meta webhook and managed Redis active, communicating over HTTPS with `bnb-roma` (Vercel + Neon Postgres) authenticated by `X-Internal-Secret`. See [CONTEXT.md](CONTEXT.md) and [DECISIONS.md](DECISIONS.md) for architecture details and rationale.
