# Architecture Decisions

Technical decisions made during development, with rationale.

## Delegate availability, pricing, payments & persistence to `bnb-roma`

**Decision:** Remove Google Calendar (`modules/booking/calendar.py`), local pricing (`modules/booking/pricing.py`), and WhatsApp `OK/NO` approval (`modules/approval/workflow.py`). `bnb-roma` (Vercel + Neon Postgres + Stripe) is the single source of truth for availability, nightly pricing, cleaning fees, city tax, long-stay discounts, Stripe Checkout, and 48h reminders.

**Why:** Maintaining parallel availability/pricing logic in two repos caused drift between website quotes and WhatsApp quotes, fragile Google Calendar freebusy/yellow-event state, and manual approval friction. Calling `bnb-roma` over authenticated HTTP guarantees identical quotes, atomic Postgres conflict prevention (`EXCLUDE USING gist`), and instant confirmation via Stripe.

**Trade-off:** The bot depends on `bnb-roma` being reachable (`BNB_API_URL`). Mitigated by clean error handling (`BnbApiError`) so general Q&A continues working even if the backend is temporarily unreachable.

## Instant Stripe Checkout in chat + assisted host handoff

**Decision:** New bookings complete inside WhatsApp via `booking_preview` → guest chooses 100% (`stripe`) or 30% (`deposit`) → `booking_checkout` returns the Stripe Checkout URL directly in chat → `bnb-roma` calls `POST /internal/booking-event` on payment completion. Cancellations, modifications, and friends/military conventions route to `host_handoff`, which looks up existing bookings by phone, reminds the guest of the 7-day cancellation policy, and notifies Maria & Armando on WhatsApp.

**Why:** Standard bookings require zero host intervention while exceptions (refunds, date moves, special rates) benefit from human judgment with full booking context already attached.

## First-message language detection without forcing Italian

**Decision:** Detect guest language (IT/EN/ES/FR/DE) on the very first incoming message via a zero-dependency heuristic (`detect_language` in `core/ai.py`) and load `knowledge/{lang}.txt` immediately. When uncertain, pass `detected_lang=None` so the system prompt instructs the LLM to mirror the guest's language instead of forcing Italian.

**Why:** Previously, defaulting `guest_lang` to `"it"` injected `"Respond in this language code: it"` before any intent ran, causing English/Spanish/French/German guests to receive Italian replies on their first turn.

## Single shared Redis client (chat state only)

**Decision:** Expose a single shared synchronous Redis client from `core/history.py` (`get_redis_client`) used exclusively for `history:*`, `guest_lang:*`, `msg_lock:*`, and `pending_preview:*`, with in-memory fallbacks for local development and tests.

**Why:** Eliminates duplicate Redis connection pools and removes legacy `range_lock:*` / `approval:*` / `pending_modification:*` / `pending_cancellation:*` keys that belonged to the old Calendar/Approval workflow.

## Fail-closed constant-time internal auth

**Decision:** All `/internal/*` endpoints (`/internal/booking-event`, `/internal/send-reminders`, `/internal/reset-guest`) require exact `X-Internal-Secret` equality verified with `hmac.compare_digest`, failing closed with `403` when `INTERNAL_SECRET` is empty, missing, or mismatched.

**Why:** Replaces legacy prefix-matching and guarantees unauthenticated callers cannot trigger WhatsApp notifications, reminders, or state resets.

## Intent extraction over function calling & plain FastAPI

**Decision:** Keep plain FastAPI with direct LLM SDK calls and single-line JSON intent extraction at the end of conversational replies (no LangChain/LangGraph).

**Why:** The receptionist flow is a clean request-response pipeline. Direct SDK calls keep cold starts fast, dependencies minimal, and debugging transparent.
