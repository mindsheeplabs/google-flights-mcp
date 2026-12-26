# Google Flights MCP

An MCP server that searches Google Flights for fares and times. It only reads prices: it can't book anything.

## Run it

Needs [uv](https://docs.astral.sh/uv/) and Python 3.11 or later. uv installs the rest: fast-flights, fastmcp and primp. No browser is needed.

```
uv --directory <this folder> run server.py
```

## Tools

- `search_flights`: flights between two airports, one way or return
- `get_cheapest_flights`: the same, sorted by price
- `get_best_flights`: Google's recommended flights first
- `search_cheapest_in_range`: cheapest pairs of one-way flights across a range of dates
- `find_airports`: look up airport codes in a built-in list of common airports. The searches take any IATA code.
- `get_server_status`

## Good to know

- `airlines` takes names or IATA codes, separated by commas.
- Prices are in IDR. Change `_CURRENCY` in `server.py` for another currency.
- `SEARCH FAILED` does not mean there are no flights. The message gives the reason.
- With a VPN on, Google may send its home page instead of results. Turn the VPN off.
- Google sometimes shows a "Verifying..." check. The server waits and retries, and never tries to get past it.
- Some routes (Guilin to Xi'an, for example) only load on the Google Flights website.
- Some fares show "Price unavailable", and checked bags are not shown.
- It reads data inside Google's page, so a change at Google can break it.

## Tests

```
uv run pytest
```

They use made-up Google pages and send nothing.

## Changes

### 2.0.0 (26 December 2026)

- Moved to fast-flights 3, fastmcp 4 and primp 2, and dropped the packages it no longer needs.
- Filtering by airline code (`CZ`) works; it used to remove every flight. `AirAsia`, `Jetstar`, `VietJet` and `Batik Air` now cover all of each group's codes.
- The airport list is part of this repo, and airport lookup no longer relies on fast-flights.
- Added offline tests.

### 1.1.0 (26 December 2026)

- Reads the flight data inside Google's page instead of its layout, which had stopped working on some routes.
- Says why a search failed instead of "No flights found", and lists the dates a range search missed.
- Fewer searches at once, a gap between them, and longer waits before retrying.
- No longer sends failed searches to an outside Playwright test site.
- Checks Google's security certificate.

## Built on

[fast-flights](https://github.com/AWeirdDev/flights) and [google-flights-mcp](https://github.com/tistaharahap/google-flights-mcp), which the airport list comes from.

## Licence

MIT, see [LICENSE](LICENSE). Notices for the work it builds on are in [THIRD_PARTY_LICENSES](THIRD_PARTY_LICENSES).
