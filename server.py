"""Google Flights MCP server.

Builds searches with fast-flights and reads the flight data Google embeds in its results
page. Logs go to stderr only, because stdout carries the MCP messages.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from datetime import date, datetime, timedelta
from typing import Optional

from fast_flights import FlightQuery, Passengers, create_query
from fastmcp import FastMCP
from primp import Client

from airports import search_airports_local

# All logging to stderr only
logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger(__name__)

mcp = FastMCP("google-flights")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_time(time_str: str) -> Optional[tuple[int, int]]:
    """Extract hours and minutes from a time string like '2:25 PM' or '14:25'."""
    if not time_str:
        return None
    # Try 12-hour format: "2:25 PM", "11:40 AM"
    m = re.search(r'(\d{1,2}):(\d{2})\s*(AM|PM)', time_str, re.IGNORECASE)
    if m:
        h, mi, ampm = int(m.group(1)), int(m.group(2)), m.group(3).upper()
        if ampm == 'PM' and h != 12:
            h += 12
        elif ampm == 'AM' and h == 12:
            h = 0
        return (h, mi)
    # Try 24-hour format: "14:25"
    m = re.search(r'(\d{1,2}):(\d{2})', time_str)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return None


def _time_to_minutes(h: int, m: int) -> int:
    return h * 60 + m


def _parse_hhmm(s: str) -> Optional[int]:
    """Parse 'HH:MM' constraint string to minutes since midnight."""
    if not s:
        return None
    m = re.match(r'^(\d{1,2}):(\d{2})$', s.strip())
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return None


def _flight_is_valid(f: dict) -> bool:
    """Check if a flight dict has the essential fields populated."""
    name = (f.get("name") or "").strip()
    departure = (f.get("departure") or "").strip()
    arrival = (f.get("arrival") or "").strip()
    price = (f.get("price") or "").strip()
    return bool(name and departure and arrival and price)


def _matches_time_filters(
    f: dict,
    depart_after: Optional[int],
    depart_before: Optional[int],
    arrive_after: Optional[int],
    arrive_before: Optional[int],
) -> bool:
    """Check if flight times match the time-of-day constraints (in minutes)."""
    if depart_after is not None or depart_before is not None:
        dep = _parse_time(f.get("departure", ""))
        if dep is None:
            return False
        dep_mins = _time_to_minutes(*dep)
        if depart_after is not None and dep_mins < depart_after:
            return False
        if depart_before is not None and dep_mins > depart_before:
            return False

    if arrive_after is not None or arrive_before is not None:
        arr = _parse_time(f.get("arrival", ""))
        if arr is None:
            return False
        arr_mins = _time_to_minutes(*arr)
        if arrive_after is not None and arr_mins < arrive_after:
            return False
        if arrive_before is not None and arr_mins > arrive_before:
            return False

    return True


def _matches_airline(f: dict, airlines: Optional[str]) -> bool:
    """Whether the flight is with one of the comma-separated airlines."""
    # Google has already filtered by code, and its names differ from the usual ones ("Wings Abadi Airlines").
    if not airlines or _resolve_airline_codes(airlines):
        return True
    name = (f.get("name") or "").lower()
    for airline in airlines.split(","):
        airline = airline.strip().lower()
        if not airline:
            continue
        if len(airline) == 2:
            if airline.upper() == f.get("code"):
                return True
        elif airline in name or f.get("code") in _AIRLINE_IATA_CODES.get(airline, "").split(","):
            return True
    return False


# Airline name -> IATA codes. Groups that fly under several codes list them all.
_AIRLINE_IATA_CODES = {
    "transnusa": "8B", "airasia": "AK,QZ,FD,D7,Z2", "airasia x": "D7", "airasia indonesia": "QZ",
    "batik air": "ID,OD", "garuda": "GA", "garuda indonesia": "GA", "citilink": "QG",
    "lion air": "JT", "wings air": "IW", "sriwijaya": "SJ", "nam air": "IN",
    "singapore airlines": "SQ", "scoot": "TR", "jetstar": "JQ,3K,GK", "jetstar asia": "3K",
    "cathay pacific": "CX", "thai airways": "TG", "thai smile": "WE",
    "malaysia airlines": "MH", "vietnam airlines": "VN", "vietjet": "VJ,VZ",
    "bamboo airways": "QH", "philippine airlines": "PR", "cebu pacific": "5J",
    "korean air": "KE", "asiana": "OZ", "ana": "NH", "jal": "JL",
    "japan airlines": "JL", "qantas": "QF", "virgin australia": "VA",
    "emirates": "EK", "qatar airways": "QR", "etihad": "EY",
    "turkish airlines": "TK", "lufthansa": "LH", "british airways": "BA",
    "klm": "KL", "air france": "AF", "delta": "DL", "united": "UA",
    "american airlines": "AA", "southwest": "WN", "spirit": "NK",
    "frontier": "F9", "alaska airlines": "AS", "hawaiian": "HA",
    "air canada": "AC", "westjet": "WS", "ryanair": "FR", "easyjet": "U2",
    "indigo": "6E", "spicejet": "SG", "air india": "AI",
    "china southern": "CZ", "china eastern": "MU", "air china": "CA",
    "eva air": "BR", "china airlines": "CI", "starlux": "JX",
    "thai vietjet": "VZ", "nok air": "DD", "bangkok airways": "PG",
}


def _resolve_airline_codes(airlines_str: Optional[str]) -> list[str]:
    """IATA codes to ask Google for, from comma-separated names or codes.

    Empty when any name is unknown: asking Google for only the others would hide that airline.
    _matches_airline then filters the full results by name instead.
    """
    codes = []
    for airline in (airlines_str or "").split(","):
        airline = airline.strip()
        if not airline:
            continue
        if len(airline) == 2:
            codes.append(airline.upper())
        elif airline.lower() in _AIRLINE_IATA_CODES:
            codes += _AIRLINE_IATA_CODES[airline.lower()].split(",")
        else:
            return []
    return list(dict.fromkeys(codes))


def _extract_price_number(price_str: str) -> float:
    """Extract numeric price value for sorting."""
    if not price_str:
        return float("inf")
    # Remove currency symbols and text, keep digits and dots/commas
    cleaned = re.sub(r'[^\d.,]', '', price_str)
    # Handle comma as thousands separator
    cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except (ValueError, TypeError):
        return float("inf")


def _format_flight_compact(f: dict, index: int) -> str:
    """Format a single flight as a compact one-line summary."""
    name = f.get("name", "Unknown")
    dep = f.get("departure", "?")
    arr = f.get("arrival", "?")
    dur = f.get("duration", "?")
    stops = f.get("stops", 0)
    price = f.get("price", "?")
    is_best = " [BEST]" if f.get("is_best") else ""
    stops_txt = "nonstop" if stops == 0 else f"{stops} stop{'s' if stops > 1 else ''}"
    return f"{index}. {name}{is_best} | {dep} -> {arr} | {dur} ({stops_txt}) | {price}"


# Concurrency and retry settings. Kept gentle on purpose: bursts trigger Google's
# "Verifying..." check. We never try to get past that check, only wait and retry.
_MAX_CONCURRENT = 2          # max parallel searches
_MIN_GAP = 1.5               # seconds between search starts
_MAX_ATTEMPTS = 3
_RETRY_DELAYS = [5.0, 12.0]  # seconds before attempts 2 and 3
_SEARCH_TIMEOUT = 30.0       # one attempt
_BLOCK_COOLDOWN = 45.0       # after a block, fail fast for this long
_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENT)
_CURRENCY = "IDR"
_FLIGHTS_URL = "https://www.google.com/travel/flights"
_blocked_until = 0.0
_next_start = 0.0


class SearchFailed(Exception):
    """The search did not complete. This is NOT the same as 'no flights'."""
    retry = True


class SearchBlocked(SearchFailed):
    """Google showed its automated-visitor check."""


class HomePageReturned(SearchFailed):
    """Google ignored the search and sent its home page."""
    retry = False


def _page_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S)
    return m.group(1).strip() if m else ""


def _check_page(html: str, url: str = "") -> None:
    """Raise if this is not a results page."""
    title = _page_title(html)
    if title.startswith("Verifying") or "/sorry/" in url or "unusual traffic" in html:
        raise SearchBlocked("Google asked for its automated-visitor check. Wait a few minutes and search again.")
    if "consent.google.com" in url or title.startswith("Before you continue"):
        raise SearchFailed("Google showed its cookie consent page instead of results.")
    if title.startswith("Find Cheap Flights"):
        raise HomePageReturned(
            "Google sent its home page instead of results. This happens when a VPN is on: "
            "turn the VPN off and search again."
        )


def _clock(day: list, hm: list) -> str:
    """[2027, 4, 12] + [8, 40] -> '8:40 AM on Mon, Apr 12' (Google drops zeros)."""
    hour = (hm[0] if hm else 0) or 0
    minute = (hm[1] if len(hm or []) > 1 else 0) or 0
    d = date(*day)
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'} on {d:%a, %b} {d.day}"


def _flight_from_data(item: list, is_best: bool) -> dict:
    info = item[0]
    legs = info[2]
    price = item[1][0][1] if item[1] and item[1][0] and len(item[1][0]) > 1 else None
    hours, minutes = divmod(info[9], 60)
    duration = " ".join(p for p in (f"{hours} hr" if hours else "", f"{minutes} min" if minutes else "") if p)
    return {
        "is_best": is_best,
        "code": info[0],
        "name": ", ".join(info[1]),
        "departure": _clock(info[4], info[5]),
        "arrival": _clock(info[7], info[8]),
        "duration": duration,
        "stops": len(legs) - 1,
        "price": f"{_CURRENCY} {price}" if price else "Price unavailable",
    }


def _parse_page(html: str) -> list[dict]:
    """Read the flights from the data Google embeds in the page.

    This does not depend on the page's layout, which Google changes. Raises if the page
    arrived without flight data: on some routes Google only loads it afterwards.
    """
    m = re.search(r"key: 'ds:1'.*?data:(.*?), sideChannel", html, re.S)
    if m:
        data = json.loads(m.group(1))
        groups = [(data[i], i == 2) for i in (2, 3) if len(data) > i and data[i]]
        if groups:
            flights = []
            for group, is_best in groups:
                for item in group[0] or []:
                    try:
                        flights.append(_flight_from_data(item, is_best))
                    except (IndexError, TypeError, ValueError) as e:
                        logger.warning(f"Skipped a flight that could not be read: {e!r}")
            if flights or not any(g[0][0] for g in groups):
                return flights
            raise SearchFailed("Google sent flights but they could not be read. The page format may have changed.")
    raise SearchFailed(
        "The page arrived without any flights. Google loads some routes later, or there may be none. "
        "Check this route on the Google Flights website."
    )


def _do_search_sync(
    origin: str,
    destination: str,
    departure_date: str,
    return_date: Optional[str] = None,
    seat_class: str = "economy",
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    airlines: Optional[list[str]] = None,
) -> list[dict]:
    """Synchronous core of the search, called inside a thread with a timeout."""
    legs = [(departure_date, origin, destination)]
    if return_date:
        legs.append((return_date, destination, origin))

    query = create_query(
        flights=[
            FlightQuery(date=day, from_airport=a.upper(), to_airport=b.upper(), airlines=airlines or None)
            for day, a, b in legs
        ],
        trip="round-trip" if return_date else "one-way",
        seat=seat_class,
        passengers=Passengers(
            adults=max(1, adults),
            children=children,
            infants_in_seat=infants_in_seat,
            infants_on_lap=infants_on_lap,
        ),
        language="en",
        currency=_CURRENCY,
    )

    # The same browser profile fast-flights uses. Its own fetcher hides the status code and address.
    client = Client(impersonate="chrome_145", impersonate_os="macos", referer=True, cookie_store=True, timeout=20)
    res = client.get(_FLIGHTS_URL, params=query.params())
    if res.status_code == 429:
        raise SearchBlocked("Google is limiting searches from this connection. Wait a few minutes and search again.")
    if res.status_code != 200:
        raise SearchFailed(f"Google answered with error {res.status_code}.")
    _check_page(res.text, str(res.url))
    return [f for f in _parse_page(res.text) if _flight_is_valid(f)]


async def _do_search(
    origin: str,
    destination: str,
    departure_date: str,
    return_date: Optional[str] = None,
    seat_class: str = "economy",
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    airlines: Optional[list[str]] = None,
) -> list[dict]:
    """Run fast-flights search with retries, timeout, and concurrency control.

    Args:
        airlines: List of IATA airline codes for server-side filtering (e.g. ['QZ', 'ID']).
                  These are passed in the protobuf query so Google filters before returning results.
    """
    global _blocked_until, _next_start
    route = f"{origin}->{destination} {departure_date}"
    loop = asyncio.get_running_loop()
    error: SearchFailed = SearchFailed("Unknown error.")

    for attempt in range(_MAX_ATTEMPTS):
        if attempt:
            await asyncio.sleep(_RETRY_DELAYS[attempt - 1])
        async with _SEMAPHORE:
            if time.monotonic() < _blocked_until:
                raise SearchBlocked("Google asked for its automated-visitor check a moment ago, so this search was not sent. Wait a few minutes and search again.")
            start = max(time.monotonic(), _next_start)
            _next_start = start + _MIN_GAP
            await asyncio.sleep(start - time.monotonic() if start > time.monotonic() else 0)
            try:
                valid = await asyncio.wait_for(
                    loop.run_in_executor(
                        None,
                        lambda: _do_search_sync(
                            origin, destination, departure_date, return_date,
                            seat_class, adults, children, infants_in_seat,
                            infants_on_lap, airlines,
                        ),
                    ),
                    timeout=_SEARCH_TIMEOUT,
                )
                logger.info(f"Search {route}: {len(valid)} valid (attempt {attempt + 1})")
                return valid
            except asyncio.TimeoutError:
                error = SearchFailed("The search timed out.")
            except SearchFailed as e:
                error = e
            except Exception as e:
                error = SearchFailed(f"{type(e).__name__}: {str(e)[:200]}")
        logger.warning(f"{route} attempt {attempt + 1}/{_MAX_ATTEMPTS}: {error}")
        if not error.retry:
            break

    if isinstance(error, SearchBlocked):
        _blocked_until = time.monotonic() + _BLOCK_COOLDOWN
    raise error


def _failure_text(origin: str, destination: str, when: str, error: Exception) -> str:
    return (
        f"SEARCH FAILED: {origin} -> {destination} on {when}\n{error}\n"
        "This does not mean there are no flights."
    )


def _apply_filters(
    flights: list[dict],
    depart_after: Optional[str] = None,
    depart_before: Optional[str] = None,
    arrive_after: Optional[str] = None,
    arrive_before: Optional[str] = None,
    airlines: Optional[str] = None,
) -> list[dict]:
    """Apply time and airline filters to a list of flights."""
    da = _parse_hhmm(depart_after) if depart_after else None
    db = _parse_hhmm(depart_before) if depart_before else None
    aa = _parse_hhmm(arrive_after) if arrive_after else None
    ab = _parse_hhmm(arrive_before) if arrive_before else None

    filtered = []
    for f in flights:
        if not _matches_time_filters(f, da, db, aa, ab):
            continue
        if not _matches_airline(f, airlines):
            continue
        filtered.append(f)
    return filtered


def _format_results(
    flights: list[dict],
    origin: str,
    destination: str,
    departure_date: str,
    return_date: Optional[str] = None,
    max_results: int = 10,
    title: str = "Flight Search Results",
) -> str:
    """Format flight results as compact text."""
    flights = flights[:max_results]

    header = f"{title}: {origin} -> {destination} on {departure_date}"
    if return_date:
        header += f" (return {return_date})"
    header += f"\n{len(flights)} result(s)\n" + "-" * 60

    if not flights:
        return header + "\nNo flights found matching your criteria."

    lines = [header]
    for i, f in enumerate(flights, 1):
        lines.append(_format_flight_compact(f, i))

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def search_flights(
    origin: str,
    destination: str,
    departure_date: str,
    return_date: Optional[str] = None,
    seat_class: str = "economy",
    adults: int = 1,
    children: int = 0,
    infants_in_seat: int = 0,
    infants_on_lap: int = 0,
    max_results: int = 10,
    depart_after: Optional[str] = None,
    depart_before: Optional[str] = None,
    arrive_after: Optional[str] = None,
    arrive_before: Optional[str] = None,
    airlines: Optional[str] = None,
) -> str:
    """Search for flights between two airports.

    Args:
        origin: Origin airport IATA code (e.g., 'LAX', 'JFK')
        destination: Destination airport IATA code (e.g., 'NRT', 'LHR')
        departure_date: Departure date in YYYY-MM-DD format
        return_date: Return date for round trips (YYYY-MM-DD format)
        seat_class: Seat class (economy, premium-economy, business, first)
        adults: Number of adult passengers (1-9)
        children: Number of child passengers (0-8)
        infants_in_seat: Number of infants with seats (0-5)
        infants_on_lap: Number of infants on lap (0-5)
        max_results: Maximum number of flights to return (1-50)
        depart_after: Only show flights departing after this time (HH:MM, e.g. '09:30')
        depart_before: Only show flights departing before this time (HH:MM, e.g. '22:00')
        arrive_after: Only show flights arriving after this time (HH:MM)
        arrive_before: Only show flights arriving before this time (HH:MM, e.g. '18:00')
        airlines: Comma-separated airline names or IATA codes (e.g. 'TransNusa,AirAsia' or '8B,QZ')

    Returns:
        Formatted flight search results
    """
    airline_codes = _resolve_airline_codes(airlines)
    try:
        flights = await _do_search(
            origin, destination, departure_date, return_date,
            seat_class, adults, children, infants_in_seat, infants_on_lap,
            airlines=airline_codes,
        )
    except SearchFailed as e:
        return _failure_text(origin, destination, departure_date, e)
    flights = _apply_filters(flights, depart_after, depart_before, arrive_after, arrive_before, airlines)

    return _format_results(
        flights, origin, destination, departure_date, return_date, max_results,
        title="Flight Search Results",
    )


@mcp.tool()
async def find_airports(query: str, limit: int = 10) -> str:
    """Find airports matching a search query.

    Args:
        query: Search term (city name, airport name, or IATA code)
        limit: Maximum number of results to return (1-50)

    Returns:
        Formatted list of matching airports
    """
    results = search_airports_local(query, limit)
    if not results:
        return f"'{query}' is not in the built-in airport list. Searches accept any IATA code, so use the code directly."

    lines = [f"Airport Search: '{query}' — {len(results)} result(s)", "-" * 40]
    for code, name, city, country in results:
        loc = ", ".join(p for p in [city, country] if p and p != "Unknown")
        lines.append(f"  {code}: {name} ({loc})" if loc else f"  {code}: {name}")
    return "\n".join(lines)


@mcp.tool()
async def get_cheapest_flights(
    origin: str,
    destination: str,
    departure_date: str,
    seat_class: str = "economy",
    adults: int = 1,
    max_results: int = 10,
    depart_after: Optional[str] = None,
    depart_before: Optional[str] = None,
    arrive_after: Optional[str] = None,
    arrive_before: Optional[str] = None,
    airlines: Optional[str] = None,
) -> str:
    """Find the cheapest flights for a route, sorted by price.

    Args:
        origin: Origin airport IATA code
        destination: Destination airport IATA code
        departure_date: Departure date (YYYY-MM-DD)
        seat_class: Seat class preference
        adults: Number of adult passengers
        max_results: Maximum results to return
        depart_after: Only flights departing after this time (HH:MM)
        depart_before: Only flights departing before this time (HH:MM)
        arrive_after: Only flights arriving after this time (HH:MM)
        arrive_before: Only flights arriving before this time (HH:MM)
        airlines: Comma-separated airline names or IATA codes (e.g. 'TransNusa,AirAsia' or '8B,QZ')

    Returns:
        Cheapest flights sorted by price
    """
    airline_codes = _resolve_airline_codes(airlines)
    try:
        flights = await _do_search(origin, destination, departure_date, seat_class=seat_class, adults=adults, airlines=airline_codes)
    except SearchFailed as e:
        return _failure_text(origin, destination, departure_date, e)
    flights = _apply_filters(flights, depart_after, depart_before, arrive_after, arrive_before, airlines)
    flights.sort(key=lambda f: _extract_price_number(f.get("price", "")))

    return _format_results(
        flights, origin, destination, departure_date, max_results=max_results,
        title="Cheapest Flights",
    )


@mcp.tool()
async def get_best_flights(
    origin: str,
    destination: str,
    departure_date: str,
    seat_class: str = "economy",
    adults: int = 1,
    max_results: int = 10,
    depart_after: Optional[str] = None,
    depart_before: Optional[str] = None,
    arrive_after: Optional[str] = None,
    arrive_before: Optional[str] = None,
    airlines: Optional[str] = None,
) -> str:
    """Get flights marked as 'best' by Google Flights algorithm.

    Args:
        origin: Origin airport IATA code
        destination: Destination airport IATA code
        departure_date: Departure date (YYYY-MM-DD)
        seat_class: Seat class preference
        adults: Number of adult passengers
        max_results: Maximum results to return
        depart_after: Only flights departing after this time (HH:MM)
        depart_before: Only flights departing before this time (HH:MM)
        arrive_after: Only flights arriving after this time (HH:MM)
        arrive_before: Only flights arriving before this time (HH:MM)
        airlines: Comma-separated airline names or IATA codes (e.g. 'TransNusa,AirAsia' or '8B,QZ')

    Returns:
        Best flights as determined by Google
    """
    airline_codes = _resolve_airline_codes(airlines)
    try:
        flights = await _do_search(origin, destination, departure_date, seat_class=seat_class, adults=adults, airlines=airline_codes)
    except SearchFailed as e:
        return _failure_text(origin, destination, departure_date, e)
    flights = _apply_filters(flights, depart_after, depart_before, arrive_after, arrive_before, airlines)
    # Prioritize best-flagged flights
    best = [f for f in flights if f.get("is_best")]
    others = [f for f in flights if not f.get("is_best")]
    flights = best + others

    return _format_results(
        flights, origin, destination, departure_date, max_results=max_results,
        title="Best Flights",
    )


@mcp.tool()
async def search_cheapest_in_range(
    origin: str,
    destination: str,
    date_from: str,
    date_to: str,
    trip_days_min: int = 7,
    trip_days_max: int = 10,
    seat_class: str = "economy",
    adults: int = 1,
    depart_after: Optional[str] = None,
    depart_before: Optional[str] = None,
    arrive_after: Optional[str] = None,
    arrive_before: Optional[str] = None,
    airlines: Optional[str] = None,
    max_results: int = 10,
) -> str:
    """Search for the cheapest flights across a date range.

    Iterates over departure dates and finds the best-priced options.
    For each departure date, checks return dates within the trip duration range.

    Args:
        origin: Origin airport IATA code
        destination: Destination airport IATA code
        date_from: Start of date range (YYYY-MM-DD)
        date_to: End of date range (YYYY-MM-DD)
        trip_days_min: Minimum trip duration in days (default 7)
        trip_days_max: Maximum trip duration in days (default 10)
        seat_class: Seat class preference
        adults: Number of adult passengers
        depart_after: Only flights departing after this time (HH:MM)
        depart_before: Only flights departing before this time (HH:MM)
        arrive_after: Only flights arriving after this time (HH:MM)
        arrive_before: Only flights arriving before this time (HH:MM)
        airlines: Comma-separated airline names or IATA codes (e.g. 'TransNusa,AirAsia' or '8B,QZ')
        max_results: Maximum number of best options to return

    Returns:
        Best flight combos across the date range, sorted by total price
    """
    start = date.fromisoformat(date_from)
    end = date.fromisoformat(date_to)

    if end <= start:
        return "Error: date_to must be after date_from"
    if (end - start).days > 62:
        return "Error: date range cannot exceed 62 days"

    # Collect departure dates
    current = start
    dates_to_search = []
    while current <= end:
        dates_to_search.append(current.isoformat())
        current += timedelta(days=1)

    airline_codes = _resolve_airline_codes(airlines)
    total_outbound = len(dates_to_search)
    logger.info(f"Searching {total_outbound} departure dates for {origin}->{destination} (concurrent)")

    # --- Phase 1: Search all outbound dates concurrently ---
    async def _search_outbound(dep_date: str) -> tuple[str, list[dict]]:
        flights = await _do_search(
            origin, destination, dep_date,
            seat_class=seat_class, adults=adults, airlines=airline_codes,
        )
        flights = _apply_filters(flights, depart_after, depart_before, arrive_after, arrive_before, airlines)
        return dep_date, flights

    outbound_results = await asyncio.gather(
        *[_search_outbound(d) for d in dates_to_search],
        return_exceptions=True,
    )

    outbound_by_date: dict[str, list[dict]] = {}
    outbound_ok = 0
    outbound_fail = 0
    failed: list[str] = []
    for day, result in zip(dates_to_search, outbound_results):
        if isinstance(result, Exception):
            outbound_fail += 1
            failed.append(f"out {day}: {result}")
            continue
        dep_date, flights = result
        if flights:
            outbound_by_date[dep_date] = flights
            outbound_ok += 1

    logger.info(f"Outbound phase: {outbound_ok} dates with flights, {outbound_fail} failures, out of {total_outbound}")

    if not outbound_by_date and failed:
        return _failure_text(origin, destination, f"{date_from} to {date_to}", Exception("\n".join(failed)))
    if not outbound_by_date:
        return (
            f"No outbound flights found for {origin} -> {destination} "
            f"between {date_from} and {date_to} matching your criteria."
        )

    # --- Phase 2: Search return dates concurrently ---
    # Deduplicate return dates (multiple dep dates may share the same return date)
    all_return_dates: set[str] = set()
    for dep_date in outbound_by_date:
        dep_dt = date.fromisoformat(dep_date)
        for days in range(trip_days_min, trip_days_max + 1):
            all_return_dates.add((dep_dt + timedelta(days=days)).isoformat())

    logger.info(f"Searching {len(all_return_dates)} unique return dates for {destination}->{origin} (concurrent)")

    async def _search_return(ret_date: str) -> tuple[str, list[dict]]:
        flights = await _do_search(
            destination, origin, ret_date,
            seat_class=seat_class, adults=adults, airlines=airline_codes,
        )
        flights = _apply_filters(flights, depart_after, depart_before, arrive_after, arrive_before, airlines)
        return ret_date, flights

    return_results = await asyncio.gather(
        *[_search_return(d) for d in sorted(all_return_dates)],
        return_exceptions=True,
    )

    return_by_date: dict[str, list[dict]] = {}
    return_ok = 0
    return_fail = 0
    for day, result in zip(sorted(all_return_dates), return_results):
        if isinstance(result, Exception):
            return_fail += 1
            failed.append(f"back {day}: {result}")
            continue
        ret_date, flights = result
        if flights:
            return_by_date[ret_date] = flights
            return_ok += 1

    logger.info(f"Return phase: {return_ok} dates with flights, {return_fail} failures, out of {len(all_return_dates)}")

    # --- Phase 3: Build combos from cached results (no more HTTP) ---
    combos: list[dict] = []

    for dep_date, out_flights in outbound_by_date.items():
        dep_dt = date.fromisoformat(dep_date)
        for days in range(trip_days_min, trip_days_max + 1):
            ret_date = (dep_dt + timedelta(days=days)).isoformat()
            ret_flights = return_by_date.get(ret_date, [])
            if not ret_flights:
                continue

            # Only keep cheapest outbound + cheapest return per date combo
            best_out = min(out_flights, key=lambda f: _extract_price_number(f.get("price", "")))
            best_ret = min(ret_flights, key=lambda f: _extract_price_number(f.get("price", "")))
            out_price = _extract_price_number(best_out.get("price", ""))
            ret_price = _extract_price_number(best_ret.get("price", ""))
            total = out_price + ret_price
            if total < float("inf"):
                combos.append({
                    "dep_date": dep_date,
                    "ret_date": ret_date,
                    "trip_days": days,
                    "outbound": best_out,
                    "return": best_ret,
                    "out_price": out_price,
                    "ret_price": ret_price,
                    "total_price": total,
                })

    if not combos and failed:
        return _failure_text(origin, destination, f"{date_from} to {date_to}", Exception("\n".join(failed)))
    if not combos:
        return (
            f"Found outbound flights but no matching return flights for "
            f"{destination} -> {origin} within {trip_days_min}-{trip_days_max} day range."
        )

    # Sort by total price and take best
    combos.sort(key=lambda c: c["total_price"])
    best = combos[:max_results]

    # Format output
    lines = [
        f"Cheapest Roundtrips: {origin} -> {destination}",
        f"Date range: {date_from} to {date_to} | Trip: {trip_days_min}-{trip_days_max} days",
        f"Found {len(combos)} valid combos, showing top {len(best)}",
        "-" * 70,
    ]

    for i, c in enumerate(best, 1):
        out = c["outbound"]
        ret = c["return"]
        lines.append(
            f"\n#{i} — Total: {c['out_price'] + c['ret_price']:.0f} | {c['trip_days']} days"
        )
        lines.append(
            f"  OUT {c['dep_date']}: {out.get('name','')} | "
            f"{out.get('departure','')} -> {out.get('arrival','')} | "
            f"{out.get('duration','')} | {out.get('price','')}"
        )
        lines.append(
            f"  RET {c['ret_date']}: {ret.get('name','')} | "
            f"{ret.get('departure','')} -> {ret.get('arrival','')} | "
            f"{ret.get('duration','')} | {ret.get('price','')}"
        )

    if failed:
        lines.append(f"\nINCOMPLETE: {len(failed)} date(s) could not be searched, so a cheaper option may be missing:")
        lines.extend(f"  {f}" for f in failed)

    return "\n".join(lines)


@mcp.tool()
async def get_server_status() -> str:
    """Get current status and capabilities of the Google Flights MCP server.

    Returns:
        Server status information
    """
    return (
        "Google Flights MCP Server v2.0.0\n"
        "Status: online\n"
        "Data source: fast-flights (Google Flights scraper)\n"
        "Capabilities:\n"
        "  - search_flights: Search with time/airline filtering\n"
        "  - find_airports: Airport code lookup\n"
        "  - get_cheapest_flights: Price-sorted results with filtering\n"
        "  - get_best_flights: Google's recommended with filtering\n"
        "  - search_cheapest_in_range: Find cheapest across a date range\n"
        "Filters: depart_after, depart_before, arrive_after, arrive_before, airlines"
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
