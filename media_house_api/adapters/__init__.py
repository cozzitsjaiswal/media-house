"""Pluggable outbound delivery adapters."""

from .outreach import (
    AdapterError,
    DeliveryRequest,
    DeliveryResult,
    DryRunOutreachAdapter,
    SmtpEmailAdapter,
    WebhookChannelAdapter,
    build_adapter,
)

__all__ = [
    "AdapterError",
    "DeliveryRequest",
    "DeliveryResult",
    "DryRunOutreachAdapter",
    "SmtpEmailAdapter",
    "WebhookChannelAdapter",
    "build_adapter",
]
