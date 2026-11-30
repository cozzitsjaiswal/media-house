"""Pluggable outbound delivery adapters for approved outreach drafts.

Three adapters exist:

* :class:`DryRunOutreachAdapter` is the default. It records what would have
  been sent and never opens a socket.
* :class:`SmtpEmailAdapter` sends one plain-text email per draft through
  ``smtplib``. It only exists in ``live`` mode with SMTP settings present.
* :class:`WebhookChannelAdapter` posts signed JSON to a configured provider
  URL for WhatsApp/voice channels. It refuses to send when unconfigured.

Selection is driven by ``MEDIA_HOUSE_OUTREACH_MODE``: anything other than
``live`` (including unset) resolves to the dry-run adapter, so a missing or
misspelled setting can never start contacting real prospects.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Callable, Mapping

OUTREACH_MODES = ("dry_run", "live")
DEFAULT_TIMEOUT_SECONDS = 15


class AdapterError(RuntimeError):
    """Raised when an adapter is misconfigured or a provider call fails."""


@dataclass(frozen=True)
class DeliveryRequest:
    """Everything an adapter needs to deliver one approved draft."""

    draft_id: int
    prospect_id: int
    channel: str
    destination: str
    subject: str
    body: str
    company_name: str = ""
    contact_name: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeliveryResult:
    """The outcome of one adapter call."""

    status: str
    provider: str
    provider_message_id: str = ""
    error: str = ""


class OutreachAdapter:
    """Base interface: one call, one draft, no retries inside the adapter."""

    name = "base"

    def send(self, request: DeliveryRequest) -> DeliveryResult:  # pragma: no cover
        raise NotImplementedError


class DryRunOutreachAdapter(OutreachAdapter):
    """Default adapter: describe the send without touching any network."""

    name = "dry_run"

    def send(self, request: DeliveryRequest) -> DeliveryResult:
        return DeliveryResult(
            status="dry_run",
            provider=self.name,
            provider_message_id=f"dry-run-{request.draft_id}",
        )


class SmtpEmailAdapter(OutreachAdapter):
    """Send one plain-text email with the standard library only.

    ``smtp_factory`` is injectable so tests can assert on the exact message
    without a mail server. TLS is used when ``use_tls`` is set; credentials are
    only sent when a username is configured.
    """

    name = "smtp"

    def __init__(
        self,
        *,
        host: str,
        port: int = 587,
        username: str = "",
        password: str = "",
        from_address: str,
        use_tls: bool = True,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        smtp_factory: Callable[..., Any] = smtplib.SMTP,
    ) -> None:
        if not host or not from_address:
            raise AdapterError("SMTP host and from-address are required")
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.from_address = from_address
        self.use_tls = use_tls
        self.timeout = timeout
        self._smtp_factory = smtp_factory

    def build_message(self, request: DeliveryRequest) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self.from_address
        message["To"] = request.destination
        message["Subject"] = request.subject or f"Hello from Media House"
        message["X-Media-House-Draft"] = str(request.draft_id)
        message.set_content(request.body)
        return message

    def send(self, request: DeliveryRequest) -> DeliveryResult:
        message = self.build_message(request)
        try:
            with self._smtp_factory(self.host, self.port, timeout=self.timeout) as client:
                if self.use_tls:
                    client.starttls(context=ssl.create_default_context())
                if self.username:
                    client.login(self.username, self.password)
                client.send_message(message)
        except (OSError, smtplib.SMTPException) as exc:
            return DeliveryResult(status="failed", provider=self.name, error=str(exc)[:500])
        return DeliveryResult(
            status="sent",
            provider=self.name,
            provider_message_id=message["Message-ID"] or f"smtp-{request.draft_id}",
        )


class WebhookChannelAdapter(OutreachAdapter):
    """Post signed JSON to a provider webhook for WhatsApp or voice channels.

    The body is signed with the shared webhook secret so the receiver can prove
    it came from this install. An unconfigured adapter raises
    :class:`AdapterError` instead of silently pretending to deliver.
    """

    name = "webhook"

    def __init__(
        self,
        *,
        url: str,
        secret: str,
        channel: str = "whatsapp",
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        if not url or not secret:
            raise AdapterError("a provider webhook URL and secret are required")
        self.url = url
        self.secret = secret
        self.channel = channel
        self.timeout = timeout
        self._opener = opener or urllib.request.urlopen

    def build_payload(self, request: DeliveryRequest) -> bytes:
        return json.dumps(
            {
                "channel": request.channel,
                "draft_id": request.draft_id,
                "prospect_id": request.prospect_id,
                "destination": request.destination,
                "subject": request.subject,
                "body": request.body,
                "company_name": request.company_name,
                "contact_name": request.contact_name,
                "metadata": dict(request.metadata),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    def sign(self, body: bytes) -> str:
        return hmac.new(self.secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    def send(self, request: DeliveryRequest) -> DeliveryResult:
        body = self.build_payload(request)
        http_request = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Media-House-Signature": self.sign(body),
            },
        )
        try:
            with self._opener(http_request, timeout=self.timeout) as response:
                raw = response.read()
                status_code = getattr(response, "status", 200)
        except urllib.error.URLError as exc:
            return DeliveryResult(status="failed", provider=self.name, error=str(exc)[:500])
        except OSError as exc:
            return DeliveryResult(status="failed", provider=self.name, error=str(exc)[:500])
        if status_code >= 400:
            return DeliveryResult(
                status="failed", provider=self.name, error=f"provider returned HTTP {status_code}"
            )
        message_id = ""
        if raw:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict):
                message_id = str(parsed.get("message_id") or parsed.get("id") or "")
        return DeliveryResult(
            status="sent",
            provider=self.name,
            provider_message_id=message_id or f"webhook-{request.draft_id}",
        )


def build_adapter(
    *,
    mode: str,
    channel: str,
    smtp_host: str = "",
    smtp_port: int = 587,
    smtp_username: str = "",
    smtp_password: str = "",
    smtp_from: str = "",
    smtp_use_tls: bool = True,
    webhook_url: str = "",
    webhook_secret: str = "",
) -> OutreachAdapter:
    """Resolve the adapter for one channel.

    In dry-run mode (the default) the choice is always the dry-run adapter.
    In live mode an email draft needs SMTP settings and any other channel needs
    a provider webhook; a missing configuration raises ``AdapterError`` so the
    delivery is recorded as failed instead of being silently dropped.
    """
    normalized_mode = (mode or "").strip().lower() or "dry_run"
    if normalized_mode not in OUTREACH_MODES:
        raise AdapterError(
            f"unsupported outreach mode {mode!r}; expected one of {', '.join(OUTREACH_MODES)}"
        )
    if normalized_mode != "live":
        return DryRunOutreachAdapter()

    normalized_channel = (channel or "").strip().lower()
    if normalized_channel == "email":
        return SmtpEmailAdapter(
            host=smtp_host,
            port=smtp_port,
            username=smtp_username,
            password=smtp_password,
            from_address=smtp_from,
            use_tls=smtp_use_tls,
        )
    return WebhookChannelAdapter(
        url=webhook_url,
        secret=webhook_secret,
        channel=normalized_channel or "whatsapp",
    )
