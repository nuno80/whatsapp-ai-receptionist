import hashlib
import hmac
import logging
import re
from urllib.parse import urlparse

import httpx

from core.phone import normalize_phone

logger = logging.getLogger(__name__)

WA_API_VERSION = "v22.0"
WA_API_BASE = f"https://graph.facebook.com/{WA_API_VERSION}"
MAX_TEXT_LENGTH = 4096
MAX_INTERACTIVE_BODY_LENGTH = 1024
MAX_BUTTON_TITLE_LENGTH = 20
MAX_MEDIA_BYTES = 16 * 1024 * 1024

_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ALLOWED_MEDIA_HOSTS = ("fbsbx.com", "facebook.com", "whatsapp.net")
_MD_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]+(.+?)[ \t]*#*$", re.MULTILINE)
_MD_BOLD_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
_MD_BULLET_RE = re.compile(r"^[ \t]*\*[ \t]+", re.MULTILINE)
_MD_FENCE_RE = re.compile(r"^[ \t]*```[a-zA-Z0-9_-]*[ \t]*$", re.MULTILINE)


def format_whatsapp_text(text: str) -> str:
    """Normalize common Markdown syntax (**bold**, # headings, * bullets) into WhatsApp formatting."""
    if not text:
        return text
    out = _MD_FENCE_RE.sub("", text)
    out = _MD_HEADING_RE.sub(r"*\1*", out)
    out = _MD_BOLD_RE.sub(r"*\1*", out)
    out = _MD_BULLET_RE.sub("• ", out)
    return out.strip()


def validate_webhook_signature(body: bytes, signature: str, app_secret: str) -> bool:
    """Validate Meta webhook HMAC-SHA256 signature (fail-closed if app_secret is empty)."""
    if not app_secret or not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _split_text(text: str, limit: int = MAX_TEXT_LENGTH) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(" "))
        if cut <= 0:
            cut = limit
        chunk = rest[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        rest = rest[cut:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks


def _is_allowed_media_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in _ALLOWED_MEDIA_HOSTS)


class WhatsAppClient:
    def __init__(self, phone_number_id: str, access_token: str):
        self._phone_number_id = phone_number_id
        self._token = access_token
        self._client = httpx.AsyncClient(timeout=30)

    @property
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}"}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post_message(self, payload: dict) -> None:
        url = f"{WA_API_BASE}/{self._phone_number_id}/messages"
        resp = await self._client.post(url, json=payload, headers=self._headers)
        if not resp.is_success:
            logger.error("WhatsApp send error %s: %s", resp.status_code, resp.text)
            resp.raise_for_status()

    async def send_text(self, to: str, text: str) -> None:
        to = normalize_phone(to)
        for chunk in _split_text(text):
            await self._post_message({
                "messaging_product": "whatsapp",
                "to": to,
                "type": "text",
                "text": {"body": chunk},
            })

    async def send_reply_buttons(self, to: str, body_text: str, buttons: list[tuple[str, str]]) -> None:
        """Send an interactive message with up to 3 quick-reply buttons (falls back to text if >1024 chars)."""
        if not buttons or len(body_text) > MAX_INTERACTIVE_BODY_LENGTH:
            await self.send_text(to, body_text)
            return
        to = normalize_phone(to)
        await self._post_message({
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body_text},
                "action": {
                    "buttons": [
                        {
                            "type": "reply",
                            "reply": {
                                "id": str(btn_id)[:256],
                                "title": str(title).strip()[:MAX_BUTTON_TITLE_LENGTH],
                            },
                        }
                        for btn_id, title in buttons[:3]
                    ]
                },
            },
        })

    async def send_cta_url_button(self, to: str, body_text: str, button_text: str, url: str) -> None:
        """Send an interactive CTA URL button (falls back to plain text if body exceeds 1024 chars)."""
        if not url or len(body_text) > MAX_INTERACTIVE_BODY_LENGTH:
            await self.send_text(to, f"{body_text}\n{url}".strip())
            return
        to = normalize_phone(to)
        await self._post_message({
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "cta_url",
                "body": {"text": body_text},
                "action": {
                    "name": "cta_url",
                    "parameters": {
                        "display_text": str(button_text).strip()[:MAX_BUTTON_TITLE_LENGTH],
                        "url": url,
                    },
                },
            },
        })

    async def send_template(
        self,
        to: str,
        template_name: str,
        language_code: str = "it",
        body_params: list[str] | None = None,
    ) -> None:
        to = normalize_phone(to)
        template: dict = {
            "name": template_name,
            "language": {"code": language_code},
        }
        if body_params:
            template["components"] = [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": str(p)} for p in body_params],
                }
            ]
        await self._post_message({
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": template,
        })

    async def download_media(self, media_id: str) -> tuple[bytes, str]:
        if not isinstance(media_id, str) or not _MEDIA_ID_RE.fullmatch(media_id):
            raise ValueError("Invalid media_id")
        url = f"{WA_API_BASE}/{media_id}"
        resp = await self._client.get(url, headers=self._headers)
        resp.raise_for_status()
        data = resp.json()
        download_url = data.get("url")
        if not isinstance(download_url, str) or not _is_allowed_media_url(download_url):
            raise ValueError(f"Disallowed media download URL: {download_url!r}")
        mime_type = data.get("mime_type", "audio/ogg")

        buf = bytearray()
        async with self._client.stream("GET", download_url, headers=self._headers) as media_resp:
            media_resp.raise_for_status()
            content_length = media_resp.headers.get("content-length")
            if content_length is not None and content_length.isdigit() and int(content_length) > MAX_MEDIA_BYTES:
                raise ValueError(f"Media exceeds max size ({MAX_MEDIA_BYTES} bytes)")
            async for chunk in media_resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_MEDIA_BYTES:
                    raise ValueError(f"Media exceeds max size ({MAX_MEDIA_BYTES} bytes)")
        return bytes(buf), mime_type
