"""Templated route matching and limit precedence for the rate limiter.

The limiter resolves a concrete request path to the route template it
addresses (``/api/jobs/41/retry`` -> ``/api/jobs/{job_id}/retry``) so one entry
covers every id. These tests pin that resolution and the documented precedence:
exact key, template key, the ``rate_limit_config`` layer, then the default.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from media_house_api import main as api_main  # noqa: E402
from test_api import _app  # noqa: E402

RETRY_TEMPLATE = "POST:/api/jobs/{job_id}/retry"
RETRY_EXACT = "POST:/api/jobs/7/retry"
PAY_TEMPLATE = "POST:/api/invoices/{invoice_id}/pay"
COMPANY_READ = "GET:/api/companies/{company_id}"


@pytest.fixture()
def client():
    test_client, tmp = _app()
    try:
        yield test_client
    finally:
        tmp.cleanup()


def _limit(limit: int) -> dict:
    return {"limit": limit, "window_seconds": 60}


def test_template_key_covers_every_path_parameter(client, monkeypatch):
    """One template entry bounds all ids: a fresh id is not a fresh budget."""
    monkeypatch.setitem(api_main.per_endpoint_rate_limits, RETRY_TEMPLATE, _limit(2))

    # Unauthenticated requests are 401 while allowed, so the tally isolates
    # the limiter from the endpoint's own auth behaviour.
    assert [client.post("/api/jobs/41/retry").status_code for _ in range(3)] == [
        401,
        401,
        429,
    ]
    # A different id addressed the same route: it shares the template budget.
    assert client.post("/api/jobs/999/retry").status_code == 429


def test_exact_key_beats_the_template(client, monkeypatch):
    """A pinned path is governed by its exact key, its siblings by the template."""
    monkeypatch.setitem(api_main.per_endpoint_rate_limits, RETRY_TEMPLATE, _limit(1))
    monkeypatch.setitem(api_main.per_endpoint_rate_limits, RETRY_EXACT, _limit(3))

    assert [client.post(RETRY_EXACT.removeprefix("POST:")).status_code for _ in range(4)] == [
        401,
        401,
        401,
        429,
    ]
    # Sibling path still falls to the template's tighter ceiling.
    assert [client.post("/api/jobs/8/retry").status_code for _ in range(2)] == [401, 429]


def test_rate_limit_config_layer_is_used_and_outranked(client, monkeypatch):
    """The second table applies only when the first has no entry for the path."""
    monkeypatch.setitem(api_main.rate_limit_config, COMPANY_READ, _limit(1))
    assert [client.get("/api/companies/1").status_code for _ in range(2)] == [401, 429]

    # An entry in per_endpoint_rate_limits outranks the same key there.
    monkeypatch.setitem(api_main.per_endpoint_rate_limits, COMPANY_READ, _limit(2))
    api_main._reset_rate_limit_counts()
    assert [client.get("/api/companies/1").status_code for _ in range(3)] == [401, 401, 429]


def test_unrouted_path_falls_to_the_default(client, monkeypatch):
    """A path no router owns is counted per concrete path, at the default."""
    monkeypatch.setattr(api_main, "DEFAULT_RATE_LIMIT", _limit(1))

    assert client.get("/api/does-not-exist").status_code == 404
    assert client.get("/api/does-not-exist").status_code == 429


def test_429_envelope_and_unrelated_health_still_served(client, monkeypatch):
    """The 429 keeps the app's error envelope and a Retry-After, per route key."""
    monkeypatch.setitem(api_main.per_endpoint_rate_limits, PAY_TEMPLATE, _limit(1))

    assert client.post("/api/invoices/5/pay").status_code == 401
    response = client.post("/api/invoices/5/pay")

    assert response.status_code == 429
    assert int(response.headers["retry-after"]) >= 1
    assert "x-request-id" in response.headers
    assert response.json() == {
        "code": "too_many_requests",
        "message": "too many requests",
        "errors": [],
    }
    # A different path has its own counter and is unaffected.
    assert client.get("/api/health").status_code == 200


def test_path_converter_template_spans_slashes(client, monkeypatch):
    """``{asset_path:path}`` matches nested assets and shares one budget."""
    monkeypatch.setitem(
        api_main.per_endpoint_rate_limits, "GET:/assets/{asset_path:path}", _limit(2)
    )

    assert client.get("/assets/css/site.css").status_code != 429
    assert client.get("/assets/js/deep/app.bundle.js").status_code != 429
    assert client.get("/assets/other.png").status_code == 429


def test_unrouted_paths_share_one_bucket(client, monkeypatch):
    """Distinct 404 paths cost one counter, not one per guessed URL."""
    monkeypatch.setattr(api_main, "DEFAULT_RATE_LIMIT", _limit(2))

    assert client.get("/no-such-path-1").status_code == 404
    assert client.get("/no-such-path-2").status_code == 404
    # The bucket is shared, so the third distinct miss is already over budget.
    assert client.get("/no-such-path-3").status_code == 429

    assert [key[1] for key in api_main._rate_limit_counts] == [
        api_main.UNROUTED_KEY_PATH
    ]


def test_counter_map_is_bounded_under_a_key_flood(monkeypatch):
    """The map evicts instead of growing with every distinct key."""
    monkeypatch.setattr(api_main, "_RATE_LIMIT_MAX_KEYS", 16)
    api_main._reset_rate_limit_counts()

    for index in range(500):
        api_main._check_rate_limit(("GET", f"/scan/{index}", "10.0.0.1"), 1000, 60)

    assert len(api_main._rate_limit_counts) <= 16
