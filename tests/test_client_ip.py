"""Unit tests for trusted-proxy-aware client address resolution."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_house.errors import ValidationError  # noqa: E402
from media_house_api.net import parse_trusted_proxies, resolve_client_ip  # noqa: E402


def _request(peer: str | None, forwarded: str | None = None):
    headers = {} if forwarded is None else {"x-forwarded-for": forwarded}
    return SimpleNamespace(
        client=SimpleNamespace(host=peer) if peer is not None else None,
        headers=headers,
    )


class ResolveClientIpTest(unittest.TestCase):
    def test_untrusted_peer_cannot_spoof_the_header(self):
        self.assertEqual(
            resolve_client_ip(_request("198.51.100.4", "203.0.113.9"), parse_trusted_proxies("10.0.0.0/8")),
            "198.51.100.4",
        )

    def test_without_configured_proxies_the_peer_wins(self):
        self.assertEqual(
            resolve_client_ip(_request("198.51.100.4", "203.0.113.9"), parse_trusted_proxies("")),
            "198.51.100.4",
        )

    def test_trusted_proxy_uses_the_rightmost_untrusted_hop(self):
        trusted = parse_trusted_proxies("10.0.0.0/8")
        self.assertEqual(
            resolve_client_ip(_request("10.0.0.5", "203.0.113.9, 10.0.0.5"), trusted),
            "203.0.113.9",
        )

    def test_trusted_chain_skips_every_trusted_hop(self):
        trusted = parse_trusted_proxies("10.0.0.0/8, 192.0.2.0/24")
        self.assertEqual(
            resolve_client_ip(
                _request("10.0.0.5", "203.0.113.9, 192.0.2.10, 10.0.0.6"), trusted
            ),
            "203.0.113.9",
        )

    def test_chain_of_only_trusted_hops_falls_back_to_the_peer(self):
        trusted = parse_trusted_proxies("10.0.0.0/8")
        self.assertEqual(
            resolve_client_ip(_request("10.0.0.5", "10.0.0.6, 10.0.0.7"), trusted),
            "10.0.0.5",
        )

    def test_malformed_hop_is_not_trusted(self):
        trusted = parse_trusted_proxies("10.0.0.0/8")
        self.assertEqual(
            resolve_client_ip(_request("10.0.0.5", "not-an-ip, 10.0.0.5"), trusted), "10.0.0.5"
        )

    def test_missing_header_uses_the_peer(self):
        trusted = parse_trusted_proxies("10.0.0.5")
        self.assertEqual(resolve_client_ip(_request("10.0.0.5"), trusted), "10.0.0.5")

    def test_no_peer_is_reported_as_unknown(self):
        self.assertEqual(resolve_client_ip(_request(None, "203.0.113.9"), ()), "unknown")

    def test_ipv6_proxy_and_client(self):
        trusted = parse_trusted_proxies("2001:db8::/32")
        self.assertEqual(
            resolve_client_ip(
                _request("2001:db8::1", "2001:db9::7, 2001:db8::1"), trusted
            ),
            "2001:db9::7",
        )

    def test_invalid_configuration_entry_is_rejected(self):
        with self.assertRaises(ValidationError):
            parse_trusted_proxies("10.0.0.0/8, proxy.internal")
        # A bare address is accepted as a single-host network.
        self.assertEqual(len(parse_trusted_proxies("10.0.0.5")), 1)


if __name__ == "__main__":
    unittest.main()
