"""Improved Google Flights MCP Server.

Fixes from upstream:
- Filters out flights with missing/empty details
- Caps internal scraping to avoid empty results
- Adds time-of-day filtering (depart_after, arrive_before, etc.)
- Adds airline filtering
- Adds date range search for finding cheapest across a period
- Compact output format to fit more results in context
- No stdout banner (all logging to stderr)
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Optional

from fast_flights import FlightData as _OrigFlightData, Passengers, get_flights
from fast_flights import flights_pb2 as PB
from fastmcp import FastMCP

# All logging to stderr only
logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger(__name__)

mcp = FastMCP("google-flights")


# ---------------------------------------------------------------------------
# Monkey-patch: Add airline filtering to FlightData protobuf (field 6)
# This matches fast-flights v3 RC which adds `repeated string airlines = 6`
# to the FlightData protobuf message, telling Google to filter server-side.
# ---------------------------------------------------------------------------

# Correctly generated serialized FileDescriptorProto with airlines field
_PROTO_V2_BYTES = (
    b'\n\x10flights_v2.proto"\x1a\n\x07Airport\x12\x0f\n\x07airport\x18\x02 \x01(\t'
    b'"\x8e\x01\n\nFlightData\x12\x0c\n\x04date\x18\x02 \x01(\t'
    b'\x12\x1d\n\x0bfrom_flight\x18\r \x01(\x0b2\x08.Airport'
    b'\x12\x1b\n\tto_flight\x18\x0e \x01(\x0b2\x08.Airport'
    b'\x12\x16\n\tmax_stops\x18\x05 \x01(\x05H\x00\x88\x01\x01'
    b'\x12\x10\n\x08airlines\x18\x06 \x03(\tB\x0c\n\n_max_stops'
    b'"k\n\x04Info\x12\x19\n\x04data\x18\x03 \x03(\x0b2\x0b.FlightData'
    b'\x12\x13\n\x04seat\x18\t \x01(\x0e2\x05.Seat'
    b'\x12\x1e\n\npassengers\x18\x08 \x03(\x0e2\n.Passenger'
    b'\x12\x13\n\x04trip\x18\x13 \x01(\x0e2\x05.Trip'
    b'*S\n\x04Seat\x12\x10\n\x0cUNKNOWN_SEAT\x10\x00\x12\x0b\n\x07ECONOMY\x10\x01'
    b'\x12\x13\n\x0fPREMIUM_ECONOMY\x10\x02\x12\x0c\n\x08BUSINESS\x10\x03\x12\t\n\x05FIRST\x10\x04'
    b'*E\n\x04Trip\x12\x10\n\x0cUNKNOWN_TRIP\x10\x00\x12\x0e\n\nROUND_TRIP\x10\x01'
    b'\x12\x0b\n\x07ONE_WAY\x10\x02\x12\x0e\n\nMULTI_CITY\x10\x03'
    b'*_\n\tPassenger\x12\x15\n\x11UNKNOWN_PASSENGER\x10\x00\x12\t\n\x05ADULT\x10\x01'
    b'\x12\t\n\x05CHILD\x10\x02\x12\x12\n\x0eINFANT_IN_SEAT\x10\x03\x12\x11\n\rINFANT_ON_LAP\x10\x04'
    b'b\x06proto3'
)

_AIRLINE_PATCH_OK = False

try:
    from google.protobuf import descriptor_pool as _descriptor_pool
    from google.protobuf.internal import builder as _builder
    import fast_flights.flights_pb2

    # Use a separate pool to avoid symbol collisions with the already-loaded flights.proto
    _pool = _descriptor_pool.DescriptorPool()
    _pool.AddSerializedFile(_PROTO_V2_BYTES)

    _fd = _pool.FindFileByName("flights_v2.proto")
    _ns = {}
    _builder.BuildMessageAndEnumDescriptors(_fd, _ns)
    _builder.BuildTopDescriptorsAndMessages(_fd, "flights_v2_pb2", _ns)

    # Patch the PB module so get_flights() uses our extended messages
    fast_flights.flights_pb2.FlightData = _ns["FlightData"]
    fast_flights.flights_pb2.Info = _ns["Info"]
    PB.FlightData = _ns["FlightData"]
    PB.Info = _ns["Info"]
    _AIRLINE_PATCH_OK = True
    logger.info("Patched protobuf with airline filtering support (field 6)")
except Exception as e:
    logger.warning(f"Could not patch protobuf for airline filtering: {e}")
    logger.warning("Airline filtering will fall back to post-fetch filtering only")


class FlightData(_OrigFlightData):
    """Extended FlightData with airline filtering support.

    Adds `airlines` parameter that encodes airline IATA codes into the
    protobuf query, telling Google Flights to filter server-side.
    """

    __slots__ = ("date", "from_airport", "to_airport", "max_stops", "airlines")

    def __init__(self, *, date, from_airport, to_airport, max_stops=None, airlines=None):
        super().__init__(date=date, from_airport=from_airport, to_airport=to_airport, max_stops=max_stops)
        self.airlines = airlines or []

    def attach(self, info) -> None:
        data = info.data.add()
        data.date = self.date
        data.from_flight.airport = self.from_airport
        data.to_flight.airport = self.to_airport
        if self.max_stops is not None:
            data.max_stops = self.max_stops
        if _AIRLINE_PATCH_OK:
            for code in self.airlines:
                data.airlines.append(code.upper())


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
    """Check if flight airline matches any in the comma-separated list."""
    if not airlines:
        return True
    name = (f.get("name") or "").lower()
    for airline in airlines.split(","):
        if airline.strip().lower() in name:
            return True
    return False


# Common airline name -> IATA code mapping for protobuf-level filtering
# Google Flights uses IATA codes in the protobuf query
_AIRLINE_IATA_CODES = {
    "transnusa": "8B", "airasia": "AK", "airasia x": "D7", "airasia indonesia": "QZ",
    "batik air": "ID", "garuda": "GA", "garuda indonesia": "GA", "citilink": "QG",
    "lion air": "JT", "wings air": "IW", "sriwijaya": "SJ", "nam air": "IN",
    "singapore airlines": "SQ", "scoot": "TR", "jetstar": "3K", "jetstar asia": "3K",
    "cathay pacific": "CX", "thai airways": "TG", "thai smile": "WE",
    "malaysia airlines": "MH", "vietnam airlines": "VN", "vietjet": "VJ",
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
    """Convert comma-separated airline names/codes to IATA codes for protobuf query.

    Accepts either IATA codes directly (2 chars) or airline names.
    Returns list of uppercase IATA codes.
    """
    if not airlines_str:
        return []
    codes = []
    for airline in airlines_str.split(","):
        airline = airline.strip()
        if not airline:
            continue
        # If it's already a 2-char code, use it directly
        if len(airline) == 2:
            codes.append(airline.upper())
        else:
            # Look up by name
            code = _AIRLINE_IATA_CODES.get(airline.lower())
            if code:
                codes.append(code)
            else:
                logger.warning(f"Unknown airline '{airline}', cannot map to IATA code. Will use post-fetch filter only.")
    return codes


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


# Concurrency and retry settings
_MAX_CONCURRENT = 4          # max parallel HTTP requests
_MAX_RETRIES = 3             # retry attempts per search
_RETRY_DELAYS = [1.0, 2.0, 4.0]  # exponential backoff seconds
_REQUEST_TIMEOUT = 30.0      # timeout per single search (seconds)
_SEMAPHORE = asyncio.Semaphore(_MAX_CONCURRENT)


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
    """Synchronous core of the search — called inside a thread with timeout."""
    airline_codes = airlines or []
    flight_data = [
        FlightData(
            date=departure_date,
            from_airport=origin.upper(),
            to_airport=destination.upper(),
            airlines=airline_codes,
        )
    ]
    if return_date:
        flight_data.append(
            FlightData(
                date=return_date,
                from_airport=destination.upper(),
                to_airport=origin.upper(),
                airlines=airline_codes,
            )
        )

    passengers = Passengers(
        adults=max(1, adults),
        children=children,
        infants_in_seat=infants_in_seat,
        infants_on_lap=infants_on_lap,
    )

    trip = "round-trip" if return_date else "one-way"

    result = get_flights(
        flight_data=flight_data,
        trip=trip,
        seat=seat_class,
        passengers=passengers,
        fetch_mode="fallback",
    )

    result_dict = asdict(result)
    flights = result_dict.get("flights", [])
    valid = [f for f in flights if _flight_is_valid(f)]
    return valid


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
    route = f"{origin}->{destination} {departure_date}"
    loop = asyncio.get_event_loop()

    for attempt in range(_MAX_RETRIES):
        async with _SEMAPHORE:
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
                    timeout=_REQUEST_TIMEOUT,
                )
                logger.info(f"Search {route}: {len(valid)} valid (attempt {attempt + 1})")
                return valid
            except asyncio.TimeoutError:
                logger.warning(f"Timeout on {route} (attempt {attempt + 1}/{_MAX_RETRIES})")
            except Exception as e:
                logger.warning(f"Error on {route} (attempt {attempt + 1}/{_MAX_RETRIES}): {e}")

        # Backoff before retry
        if attempt < _MAX_RETRIES - 1:
            delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
            logger.info(f"Retrying {route} in {delay}s...")
            await asyncio.sleep(delay)

    logger.error(f"All {_MAX_RETRIES} attempts failed for {route}")
    return []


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
        airlines: Comma-separated airline names or IATA codes (e.g. 'TransNusa,AirAsia' or '8B,QZ'). Known names are filtered server-side via Google; unknown names use post-fetch filtering.

    Returns:
        Formatted flight search results
    """
    airline_codes = _resolve_airline_codes(airlines)
    flights = await _do_search(
        origin, destination, departure_date, return_date,
        seat_class, adults, children, infants_in_seat, infants_on_lap,
        airlines=airline_codes,
    )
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
    from fast_flights import search_airport
    from google_flights_mcp.airport_data import search_airports_local

    results = search_airports_local(query, limit)
    if not results:
        try:
            fast_results = search_airport(query)
            if fast_results:
                results = [
                    ("N/A", e.name.replace("_", " ").title(), "Unknown", "Unknown")
                    for e in fast_results[:limit]
                ]
        except Exception:
            pass

    if not results:
        return f"No airports found matching '{query}'"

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
        airlines: Comma-separated airline names to filter

    Returns:
        Cheapest flights sorted by price
    """
    airline_codes = _resolve_airline_codes(airlines)
    flights = await _do_search(origin, destination, departure_date, seat_class=seat_class, adults=adults, airlines=airline_codes)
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
        airlines: Comma-separated airline names to filter

    Returns:
        Best flights as determined by Google
    """
    airline_codes = _resolve_airline_codes(airlines)
    flights = await _do_search(origin, destination, departure_date, seat_class=seat_class, adults=adults, airlines=airline_codes)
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
        airlines: Comma-separated airline names to filter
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
    for result in outbound_results:
        if isinstance(result, Exception):
            outbound_fail += 1
            continue
        dep_date, flights = result
        if flights:
            outbound_by_date[dep_date] = flights
            outbound_ok += 1

    logger.info(f"Outbound phase: {outbound_ok} dates with flights, {outbound_fail} failures, out of {total_outbound}")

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
    for result in return_results:
        if isinstance(result, Exception):
            return_fail += 1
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

    return "\n".join(lines)


@mcp.tool()
async def get_server_status() -> str:
    """Get current status and capabilities of the Google Flights MCP server.

    Returns:
        Server status information
    """
    return (
        "Google Flights MCP Server v1.0.0 (improved)\n"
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
