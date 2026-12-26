"""Offline tests: Google's replies are faked, nothing is sent."""
import asyncio
import json

import pytest

import server as S

LEG = [None]
FLIGHT = [["CZ", ["China Southern"], [LEG], "DPS", [2027, 4, 12], [8, 40], "CAN", [2027, 4, 12], [13], 260], [[None, 4251082]]]
NO_PRICE = [["ID", ["Batik Air"], [LEG, LEG], "DPS", [2027, 4, 12], [None, 5], "CAN", [2027, 4, 13], [0, 30], 60], [[]]]


def page(best=None, other=None, title="Denpasar to Guangzhou | Google Flights"):
    data = [None, None, best, other]
    return f"<title>{title}</title><script>AF_initDataCallback({{key: 'ds:1', hash: '1', data:{json.dumps(data)}, sideChannel: {{}}}});</script>"


@pytest.fixture
def google(monkeypatch):
    """Fake Google. Set .text and .status; .params holds each request sent."""

    class Fake:
        text, status, params = "", 200, []

    fake = Fake()
    fake.params = []

    class FakeClient:
        def __init__(self, **options):
            assert options.get("verify", True) is True

        def get(self, url, params):
            fake.params.append(params)
            return type("Reply", (), {"status_code": fake.status, "text": fake.text, "url": url})()

    monkeypatch.setattr(S, "Client", FakeClient)
    monkeypatch.setattr(S, "_RETRY_DELAYS", [0, 0])
    monkeypatch.setattr(S, "_MIN_GAP", 0)
    monkeypatch.setattr(S, "_blocked_until", 0.0)
    monkeypatch.setattr(S, "_next_start", 0.0)
    monkeypatch.setattr(S, "_SEMAPHORE", asyncio.Semaphore(2))
    return fake


def search(**extra):
    return asyncio.run(S.get_cheapest_flights("DPS", "CAN", "2027-04-12", **extra))


def test_reads_flights_and_puts_unpriced_last(google):
    google.text = page(best=[[NO_PRICE]], other=[[FLIGHT]])
    out = search()
    assert "1. China Southern | 8:40 AM on Mon, Apr 12 -> 1:00 PM on Mon, Apr 12 | 4 hr 20 min (nonstop) | IDR 4251082" in out
    assert "2. Batik Air [BEST] | 12:05 AM on Mon, Apr 12 -> 12:30 AM on Tue, Apr 13 | 1 hr (1 stop) | Price unavailable" in out


def test_time_filter(google):
    google.text = page(best=[[FLIGHT, NO_PRICE]])
    assert "1 result(s)" in search(depart_after="06:00")


@pytest.mark.parametrize(
    "text, reason, requests",
    [
        ("<title>Find Cheap Flights Worldwide</title>", "VPN", 1),
        ("<title>Verifying...</title>", "automated-visitor check", 3),
        (page(), "without any flights", 3),
        (page(best=[[["changed"]]]), "could not be read", 3),
    ],
)
def test_failures_say_why(google, text, reason, requests):
    google.text = text
    out = search()
    assert out.startswith("SEARCH FAILED") and reason in out
    assert len(google.params) == requests


def test_stops_asking_after_a_block(google):
    google.text = "<title>Verifying...</title>"
    search()
    sent = len(google.params)
    assert "was not sent" in search()
    assert len(google.params) == sent


def test_known_airlines_are_filtered_by_google(google):
    google.text = page(best=[[FLIGHT]])
    search()
    assert "1 result(s)" in search(airlines="CZ")
    assert "1 result(s)" in search(airlines="China Southern")
    everything, by_code, by_name = (p["tfs"] for p in google.params)
    assert by_code == by_name != everything


def test_unknown_airline_is_filtered_here(google):
    google.text = page(best=[[FLIGHT, NO_PRICE]])
    search()
    assert "0 result(s)" in search(airlines="Nowhere Air")
    out = search(airlines="Nowhere Air,CZ")
    assert "1 result(s)" in out and "China Southern" in out
    assert len({p["tfs"] for p in google.params}) == 1


def test_range_lists_failed_dates(google):
    google.status = 500
    out = asyncio.run(S.search_cheapest_in_range("DPS", "CAN", "2027-04-12", "2027-04-13", 2, 2))
    assert out.startswith("SEARCH FAILED") and "out 2027-04-12" in out and "error 500" in out


def test_airports():
    assert "DPS" in asyncio.run(S.find_airports("Denpasar"))
    assert "IATA code" in asyncio.run(S.find_airports("zzzz"))
