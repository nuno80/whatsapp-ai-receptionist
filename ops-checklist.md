# Deployment Checklist

## 1. Environment Secrets Setup
Create a `.env` file (or configure Render environment variables) based on `.env.example`.
Required keys:
- `LLM_PROVIDER` (`anthropic` or `nvidia`)
- `ANTHROPIC_API_KEY` (when `LLM_PROVIDER=anthropic`) or `LLM_API_KEY` / `NVIDIA_API_KEY` (when `LLM_PROVIDER!=anthropic`)
- `WHATSAPP_ACCESS_TOKEN`
- `WHATSAPP_PHONE_NUMBER_ID`
- `WHATSAPP_APP_SECRET`
- `WHATSAPP_VERIFY_TOKEN` (your chosen token)
- `HOST_PHONES` (comma-separated `"Name:+39..."` or `"+39..."`)
- `REDIS_URL`
- `BNB_API_URL` (URL of the `bnb-roma` backend)
- `INTERNAL_SECRET` (shared secret with `bnb-roma` and cron jobs)

Optional keys:
- `OPENAI_API_KEY` (for WhatsApp voice note transcription via Whisper)
- `WA_TEMPLATE_REMINDER` / `WA_TEMPLATE_HOST_NOTIFY` (approved Meta templates)

## 2. DNS and SSL (if self-hosting with Caddy)
- Point your domain's A record (and AAAA if using IPv6) to your VPS IP address.
- In your `.env` file, set `DOMAIN=your-public-domain.com`.
- Caddy will automatically provision and renew Let's Encrypt TLS certificates.

## 3. Backend `bnb-roma` Integration
- Availability, quotes, Stripe checkout, and Stripe webhooks are handled by `bnb-roma`.
- Ensure `BNB_API_URL` points to `bnb-roma` and `INTERNAL_SECRET` matches on both services.
- Configure `bnb-roma` to call `POST https://<YOUR-DOMAIN>/internal/booking-event` with header `X-Internal-Secret`.
- Schedule a cron job to call `POST https://<YOUR-DOMAIN>/internal/send-reminders` with header `X-Internal-Secret`.

## 4. Meta WhatsApp Business App
- In the Meta Developer Portal, go to WhatsApp > Configuration.
- Edit the webhook URL to: `https://<YOUR-DOMAIN>/webhook`
- Enter your `WHATSAPP_VERIFY_TOKEN`.
- Subscribe to the `messages` event field.

## 5. Running the Stack (Docker Compose)
- Start the application using Docker Compose:
  ```bash
  docker compose up -d
  ```
- To view logs:
  ```bash
  docker compose logs -f app
  ```
