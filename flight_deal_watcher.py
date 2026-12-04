"""
flight_deal_watcher.py

Scans cheapest cached flight prices FROM a set of departure airports (AT, DE, HU,
PL, CZ, SK, FR) TO anywhere, using the Travelpayouts Data API, builds a rolling
price baseline per route in Postgres (Supabase), and emails an alert — with a
direct booking-search link — when a fare drops well below its own historic
baseline (possible error fare / genuine deal).

Why "baseline vs anywhere" instead of a fixed price threshold:
A flat "alert under 100 EUR" misses good long-haul deals and floods you with
noise on cheap short-haul routes. Comparing each route's current price to its
OWN rolling median catches genuine anomalies regardless of distance.

Also pulls in a second, complementary layer: RSS feeds from a couple of known
manually-curated deal sites (The Flight Deal). These are
community/editorial deal spotters, not price-anomaly algorithms — they catch
things a pure stats-based scan misses, but most of their volume is
US-departure content, so entries get filtered by keyword match against your
tracked origin cities/countries before making it into your email. RSS entries
already carry their own direct link to the source post.

NOTE on RSS URLs: https://www.theflightdeal.com/feed is confirmed current
(re-checked December 2026: it serves RSS XML).

Direct flight links: for the Travelpayouts price anomalies, the email
includes a generated Aviasales search-results link (route + dates prefilled)
built from Travelpayouts' documented URL scheme. It is NOT wrapped with your
affiliate marker by default — see build_aviasales_link() for how to add one
if you want affiliate credit on bookings made through it.

Architecture notes:
- Designed to run as a stateless scheduled job (e.g. GitHub Actions cron).
- All state (price history, sent alerts, seen RSS entries) lives in Postgres
  (Supabase free tier), never on local disk, so the GitHub Actions container
  can be thrown away between runs without losing the baseline.
- The baseline needs a few runs of history before it can flag anything, so
  don't expect alerts on day one — that's expected, not a bug.

Requirements: pip install requests feedparser psycopg2-binary
Env vars required:
  TRAVELPAYOUTS_TOKEN  - your Travelpayouts Data API token
  GMAIL_ADDRESS        - the Gmail account the alert is sent FROM
  GMAIL_APP_PASSWORD   - a Gmail App Password (NOT your normal password)
  DATABASE_URL         - Supabase Postgres connection string
Optional:
  ALERT_TO             - who receives the alert (defaults to GMAIL_ADDRESS)
  AVIASALES_MARKER     - your Travelpayouts partner ID, to earn affiliate
                          credit on links clicked from the email (optional)
"""

import os
import sys
import time
import smtplib
from email.mime.text import MIMEText
from datetime import datetime, timedelta, timezone

import requests
import feedparser
import psycopg2
from psycopg2.extras import execute_values

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

def _require_env(name):
    """A missing secret should say which one, not die with a bare KeyError."""
    value = os.environ.get(name)
    if not value:
        sys.exit(f"[FATAL] Environment variable {name} is missing or empty "
                 f"(set it as a GitHub Actions secret).")
    return value


TRAVELPAYOUTS_TOKEN = _require_env("TRAVELPAYOUTS_TOKEN")
GMAIL_ADDRESS = _require_env("GMAIL_ADDRESS").strip()
# Google shows app passwords as "abcd efgh ijkl mnop". A pasted copy can carry spaces, a
# non-breaking space or a trailing newline; none of it belongs to the password.
GMAIL_APP_PASSWORD = "".join(_require_env("GMAIL_APP_PASSWORD").split())
ALERT_TO = os.environ.get("ALERT_TO") or GMAIL_ADDRESS
DATABASE_URL = _require_env("DATABASE_URL")
AVIASALES_MARKER = os.environ.get("AVIASALES_MARKER")  # optional

CURRENCY = "eur"

# Departure airports — trimmed to the 4 closest hubs to cut GitHub Actions
# runtime (was 13 origins; each origin multiplies both API calls and DB
# round-trips). Extend again later if Actions minutes stop being a concern.
ORIGINS = {
    "BTS": "Bratislava",
    "VIE": "Vienna",
    "BUD": "Budapest",
    "PRG": "Prague",
}

# Anomaly-detection thresholds — tune these once you see real data.
MIN_SAMPLES_FOR_BASELINE = 5      # need this many prior observations per route
DEAL_RATIO_THRESHOLD = 0.55       # alert if price <= 55% of rolling median
MIN_ABSOLUTE_SAVING_EUR = 30      # ignore noise on already-cheap routes

API_BASE = "https://api.travelpayouts.com/v1/prices/cheap"

# Ryanair publishes the cheapest one-way fare per destination through the (undocumented) fare
# finder behind its own "cheap flights" page. Used only for these origins, twice a day, one
# request each. Its prices get their own trip_type so the baseline is never mixed with the
# Travelpayouts cache. The endpoint is not an official API and may change without notice.
RYANAIR_ORIGINS = ("BTS", "VIE")
RYANAIR_TRIP_TYPE = "one_way_ryanair"
RYANAIR_DAYS_AHEAD = 120
RYANAIR_API = "https://services-api.ryanair.com/farfnd/v4/oneWayFares"
RYANAIR_USER_AGENT = "FKsLabFlightWatcher/1.0 (personal use; +https://fkslab.com)"

# RSS deal feeds — see NOTE in the module docstring about verifying these.
# (Secret Flying was removed: its /feed/ URL returns an HTML page, not RSS.)
RSS_FEEDS = [
    "https://www.theflightdeal.com/feed",
]

# Keywords used to match RSS post titles/summaries against our tracked
# origins. Built from ORIGINS city names + country names, lowercased. Add
# synonyms here if a country/city keeps getting missed (e.g. "prague" vs
# "praha").
RSS_KEYWORDS = [name.lower() for name in ORIGINS.values()] + [
    "austria", "germany", "hungary", "poland", "czech", "slovakia", "france",
    "vienna", "warsaw", "budapest", "prague", "paris", "berlin", "frankfurt",
    "munich",
]

# ---------------------------------------------------------------------------
# DB LAYER (Postgres / Supabase)
# ---------------------------------------------------------------------------

def connect_with_retry(attempts=3, delay_seconds=10):
    """psycopg2.connect with a timeout (it can otherwise hang for minutes) and a couple of retries."""
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            return psycopg2.connect(DATABASE_URL, connect_timeout=30)
        except psycopg2.OperationalError as e:
            last_error = e
            print(f"[WARN] DB connect attempt {attempt}/{attempts} failed: {e}")
            if attempt < attempts:
                time.sleep(delay_seconds)
    raise last_error


def get_db_connection():
    """
    Connects to Supabase Postgres using the DATABASE_URL secret.
    Get this string from: Supabase project -> Settings -> Database ->
    Connection string -> URI (use the "Session pooler" one for scripts that
    run briefly and disconnect, which is exactly this use case).
    """
    conn = connect_with_retry()
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                id SERIAL PRIMARY KEY,
                origin TEXT NOT NULL,
                destination TEXT NOT NULL,
                price REAL NOT NULL,
                trip_type TEXT NOT NULL,       -- 'one_way' or 'return'
                found_at TEXT NOT NULL,
                checked_at TEXT NOT NULL
            )
        """)
        # ADD COLUMN IF NOT EXISTS lets this run safely against a table that
        # already existed before origin_name/destination_name/link were
        # added, without touching existing rows.
        cur.execute("ALTER TABLE price_history ADD COLUMN IF NOT EXISTS origin_name TEXT")
        cur.execute("ALTER TABLE price_history ADD COLUMN IF NOT EXISTS destination_name TEXT")
        cur.execute("ALTER TABLE price_history ADD COLUMN IF NOT EXISTS link TEXT")
        # get_baseline() runs once per fare; without this index every call scans the whole,
        # ever-growing table (the main reason a run takes 8-12 minutes).
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_price_history_route "
            "ON price_history (origin, destination, trip_type)"
        )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS alerts_sent (
                id SERIAL PRIMARY KEY,
                origin TEXT NOT NULL,
                destination TEXT NOT NULL,
                price REAL NOT NULL,
                sent_at TEXT NOT NULL,
                UNIQUE(origin, destination, price)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS rss_seen (
                id SERIAL PRIMARY KEY,
                entry_link TEXT NOT NULL UNIQUE,
                seen_at TEXT NOT NULL
            )
        """)
    conn.commit()
    return conn


def load_city_names():
    """
    Fetches Travelpayouts' public city dictionary (no token needed — it's a
    static file) and returns a {IATA_code: city_name} dict, used to store
    human-readable names alongside codes in price_history. Called once per
    run; if it fails, the script still works, just without names.
    """
    try:
        resp = requests.get("https://api.travelpayouts.com/data/en/cities.json", timeout=30)
        resp.raise_for_status()
        cities = resp.json()
        return {c["code"]: c["name"] for c in cities if c.get("code")}
    except (requests.RequestException, ValueError) as e:
        print(f"[WARN] Could not load city names dictionary: {e}")
        return {}


def save_prices(conn, rows):
    """Inserts all observations of one origin/trip_type in a single statement.

    `rows` are (origin, destination, price, trip_type, found_at, origin_name,
    destination_name, link) tuples. One round-trip instead of one per fare: with a few hundred
    fares per origin and a remote database, per-row inserts (plus per-row baseline queries)
    made a run take ~10 minutes. No commit here — main() commits once per batch."""
    if not rows:
        return
    checked_at = datetime.now(timezone.utc).isoformat()
    values = [(o, d, p, t, f, checked_at, on, dn, lk) for (o, d, p, t, f, on, dn, lk) in rows]
    with conn.cursor() as cur:
        execute_values(
            cur,
            "INSERT INTO price_history "
            "(origin, destination, price, trip_type, found_at, checked_at, "
            " origin_name, destination_name, link) VALUES %s",
            values,
            page_size=500,
        )


def get_baselines(conn, origin, trip_type):
    """{destination: (sample_count, median_price)} for one origin/trip_type, BEFORE today's fetch.

    One grouped query for the whole batch; the median is computed in SQL (same value as
    statistics.median) so only two numbers per route travel over the network."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT destination, count(*), percentile_cont(0.5) WITHIN GROUP (ORDER BY price) "
            "FROM price_history WHERE origin=%s AND trip_type=%s GROUP BY destination",
            (origin, trip_type),
        )
        return {dest: (count, float(median)) for dest, count, median in cur.fetchall()}


def already_alerted(conn, origin, destination, price):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM alerts_sent WHERE origin=%s AND destination=%s AND price=%s",
            (origin, destination, price),
        )
        row = cur.fetchone()
    return row is not None


def mark_alerted(conn, origin, destination, price):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO alerts_sent (origin, destination, price, sent_at) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (origin, destination, price, datetime.now(timezone.utc).isoformat()),
        )
    conn.commit()


def is_rss_entry_seen(conn, link):
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM rss_seen WHERE entry_link=%s", (link,))
        row = cur.fetchone()
    return row is not None


def mark_rss_entry_seen(conn, link):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO rss_seen (entry_link, seen_at) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (link, datetime.now(timezone.utc).isoformat()),
        )
    conn.commit()

# ---------------------------------------------------------------------------
# AVIASALES DEEP LINK
# ---------------------------------------------------------------------------

def build_aviasales_link(origin, destination, depart_at, return_at=None, adults=1):
    """
    Builds a direct link to the Aviasales search-results page, prefilled with
    route + dates, using Travelpayouts' documented URL scheme:
      https://www.aviasales.com/search/{ORIGIN}{DDMM}{DEST}{DDMM?}{passengers}

    depart_at / return_at are ISO datetime strings as returned by the
    Travelpayouts API (e.g. "2026-11-03T14:20:00Z").

    This link works and is bookable as-is with no affiliate tracking. If you
    want affiliate credit for bookings made through it, set the
    AVIASALES_MARKER env var to your Travelpayouts partner ID — appended
    below as a query param, which is the general Travelpayouts tracking
    convention. Verify it actually attributes correctly against your
    Travelpayouts stats before relying on it for real income tracking.
    """
    try:
        depart_dt = datetime.fromisoformat(depart_at.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None  # can't build a reliable link without a real date

    code = f"{origin}{depart_dt.strftime('%d%m')}{destination}"

    if return_at:
        try:
            return_dt = datetime.fromisoformat(return_at.replace("Z", "+00:00"))
            code += return_dt.strftime("%d%m")
        except (ValueError, AttributeError):
            pass  # fall back to a one-way-shaped link

    code += str(adults)

    url = f"https://www.aviasales.com/search/{code}"
    if AVIASALES_MARKER:
        url += f"?marker={AVIASALES_MARKER}"
    return url

# ---------------------------------------------------------------------------
# TRAVELPAYOUTS FETCH
# ---------------------------------------------------------------------------

def next_month_label(now):
    """'YYYY-MM' of the month after `now`. December rolls over to January of the NEXT year
    (it used to give '<this year>-01', a date in the past, so no return fares were found in
    December)."""
    year = now.year + (1 if now.month == 12 else 0)
    month = now.month % 12 + 1
    return f"{year}-{month:02d}"


def fetch_cheapest_from_origin(origin, trip_type="one_way"):
    """
    Pulls cached cheapest fares FROM `origin` TO ANY destination.
    destination='-' is the Travelpayouts wildcard meaning 'all routes' — this
    is what gives 'anywhere' coverage without looping over destinations.

    Leaving depart_date/return_date empty returns the cheapest cached fare
    across whatever dates Travelpayouts has cached per destination, which
    covers 'any date' for a first pass.

    NOTE on one-way vs return: the Data API's round-trip vs one-way behavior
    depends on whether a return_date is present. The exact response shape
    for a wildcard destination with a real return_date isn't nailed down
    here — treat the 'return' pass as a TODO to verify against a couple of
    real responses (print(payload) once) before trusting it, and adjust the
    params below accordingly.
    """
    params = {
        "origin": origin,
        "destination": "-",
        "currency": CURRENCY,
        "token": TRAVELPAYOUTS_TOKEN,
    }
    if trip_type == "return":
        # TODO: verify this actually forces round-trip pricing for a wildcard
        # destination — Travelpayouts docs are written around fixed routes.
        # A rolling month a few weeks out is a reasonable first guess:
        params["return_date"] = next_month_label(datetime.now(timezone.utc))

    resp = requests.get(API_BASE, params=params, timeout=30)
    resp.raise_for_status()
    payload = resp.json()

    results = []
    if not payload.get("success"):
        # Previously this failed silently. Print diagnostics so a "success:
        # false" response (bad token, unsupported params, no cached data for
        # this route, etc.) actually shows up in the Actions log instead of
        # just leaving price_history empty with no explanation.
        print(f"[WARN] Travelpayouts success=false for origin={origin} trip_type={trip_type}")
        print(f"[WARN]   errors field: {payload.get('errors')}")
        print(f"[WARN]   full payload: {payload}")
        return results

    data = payload.get("data")
    if not data:
        print(f"[WARN] Travelpayouts success=true but empty 'data' for origin={origin} trip_type={trip_type}")
        return results
    if not isinstance(data, dict):
        print(f"[WARN] Unexpected 'data' shape ({type(data).__name__}) for origin={origin} "
              f"trip_type={trip_type}: the API format may have changed")
        return results

    airlines = {}
    for destination, entries in data.items():
        if not isinstance(entries, dict):
            continue
        for entry in entries.values():
            if not isinstance(entry, dict) or entry.get("price") is None:
                continue  # skip a malformed entry instead of failing the whole run
            depart_at = entry.get("departure_at", datetime.now(timezone.utc).isoformat())
            return_at = entry.get("return_at")  # present for round-trip entries
            airline = entry.get("airline") or "?"
            airlines[airline] = airlines.get(airline, 0) + 1
            results.append({
                "destination": destination,
                "price": entry["price"],
                "found_at": depart_at,
                "link": build_aviasales_link(origin, destination, depart_at, return_at),
            })
    # Which carriers does the Travelpayouts cache actually contain? (Is Wizz Air, "W6", in it?)
    top = sorted(airlines.items(), key=lambda kv: -kv[1])[:8]
    print(f"[INFO] carriers in Travelpayouts data for {origin} {trip_type}: "
          + ", ".join(f"{a}={n}" for a, n in top) + f" (W6 = {airlines.get('W6', 0)})")
    return results

# ---------------------------------------------------------------------------
# RYANAIR FETCH (direct, one-way, cheapest per destination)
# ---------------------------------------------------------------------------

def build_ryanair_link(origin, destination, depart_date):
    """Search link for one date; depart_date is 'YYYY-MM-DD'."""
    return ("https://www.ryanair.com/gb/en/trip/flights/select"
            f"?adults=1&teens=0&children=0&infants=0&dateOut={depart_date}&dateIn="
            f"&isConnectedFlight=false&isReturn=false&discount=0&promoCode="
            f"&originIata={origin}&destinationIata={destination}")


def fetch_ryanair_fares(origin):
    """Cheapest one-way Ryanair fare per destination from `origin`, next RYANAIR_DAYS_AHEAD days.

    Returns the same fare dicts as fetch_cheapest_from_origin. Raises on HTTP errors or an
    unexpected response shape, so a changed endpoint shows up as a red run, not as silence."""
    today = datetime.now(timezone.utc).date()
    params = {
        "departureAirportIataCode": origin,
        "outboundDepartureDateFrom": (today + timedelta(days=1)).isoformat(),
        "outboundDepartureDateTo": (today + timedelta(days=RYANAIR_DAYS_AHEAD)).isoformat(),
        "currency": CURRENCY.upper(),
        "limit": 300,
    }
    resp = requests.get(RYANAIR_API, params=params, timeout=30,
                        headers={"User-Agent": RYANAIR_USER_AGENT})
    resp.raise_for_status()
    payload = resp.json()

    fares = payload.get("fares") if isinstance(payload, dict) else None
    if fares is None:
        raise ValueError("Ryanair response has no 'fares' list (API format changed?)")
    if payload.get("nextPage"):
        print(f"[WARN] Ryanair has more than one page for {origin}; only the first is read")

    results = []
    for fare in fares:
        try:
            outbound = fare["outbound"]
            destination = outbound["arrivalAirport"]["iataCode"]
            price = float(outbound["price"]["value"])
            depart_at = outbound["departureDate"]
        except (KeyError, TypeError, ValueError):
            continue  # skip a malformed entry instead of failing the whole run
        arrival = outbound["arrivalAirport"]
        name = (arrival.get("city") or {}).get("name") or arrival.get("name")
        results.append({
            "destination": destination,
            "destination_name": name,
            "price": price,
            "found_at": depart_at,
            "link": build_ryanair_link(origin, destination, depart_at[:10]),
        })
    return results

# ---------------------------------------------------------------------------
# RSS FETCH (community/editorial deal sites)
# ---------------------------------------------------------------------------

def fetch_rss_deals(conn):
    """
    Pulls entries from RSS_FEEDS, keeps only ones whose title or summary
    mentions one of our tracked cities/countries, and skips entries already
    seen on a previous run (tracked in rss_seen). Each entry's own link
    (entry.link) is the direct link to the deal post.

    This is intentionally a simple substring match, not NLP — it will miss
    posts that mention only an airport code (e.g. "VIE") without the city
    name, and can false-positive on unrelated mentions. Good enough as a
    first pass; tighten later if it's too noisy.
    """
    matches = []
    matched_links = set()
    for feed_url in RSS_FEEDS:
        try:
            parsed = feedparser.parse(feed_url)
        except Exception as e:
            print(f"[WARN] RSS fetch failed for {feed_url}: {e}")
            continue

        if parsed.bozo and not parsed.entries:
            print(f"[WARN] RSS feed looks broken or unreachable: {feed_url}")
            continue

        for entry in parsed.entries:
            link = entry.get("link", "")
            if not link or is_rss_entry_seen(conn, link):
                continue

            title = entry.get("title", "")
            summary = entry.get("summary", "")
            haystack = f"{title} {summary}".lower()

            if any(keyword in haystack for keyword in RSS_KEYWORDS):
                if link not in matched_links:
                    matched_links.add(link)
                    matches.append({
                        "title": title,
                        "link": link,
                        "source": feed_url,
                    })
                # A match is only marked as seen AFTER the e-mail went out (see main()),
                # otherwise a failed e-mail silently swallows the post forever.
                continue

            # Non-matching entries are marked right away, so we don't re-scan them forever.
            mark_rss_entry_seen(conn, link)

    return matches

# ---------------------------------------------------------------------------
# EMAIL
# ---------------------------------------------------------------------------

def send_alert_email(deals, rss_matches):
    if not deals and not rss_matches:
        return

    lines = []

    if deals:
        lines.append("Cenove anomalie (Travelpayouts, algoritmicky nalezene):\n")
        for d in deals:
            origin_label = d.get("origin_name") or d["origin"]
            dest_label = d.get("destination_name") or d["destination"]
            line = (
                f"  {origin_label} ({d['origin']}) -> {dest_label} ({d['destination']}): "
                f"{d['price']:.0f} {CURRENCY.upper()} "
                f"(baseline {d['baseline']:.0f}, -{d['discount_pct']:.0f}%) [{d['trip_type']}]"
            )
            lines.append(line)
            if d.get("link"):
                lines.append(f"    {d['link']}")
        lines.append("")

    if rss_matches:
        lines.append("Relevantne prispevky z deal-stranok (RSS):\n")
        for m in rss_matches:
            lines.append(f"  {m['title']}\n  {m['link']}")
        lines.append("")

    body = "\n".join(lines)

    total = len(deals) + len(rss_matches)
    msg = MIMEText(body)
    msg["Subject"] = f"Flight deal alert - {total} novych polozka/iek"
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = ALERT_TO

    _send_via_gmail(msg)


def _send_via_gmail(msg, rounds=2, delay_seconds=15):
    """Tries STARTTLS (587), then implicit SSL (465); repeats once after a pause.

    Gmail sometimes just closes the connection during login (rate limiting / a flagged runner
    IP) instead of answering 'wrong password'. That is worth a retry on the other port. A real
    rejection (SMTPAuthenticationError) is not retried: a wrong password stays wrong."""
    last_error = None
    for attempt in range(1, rounds + 1):
        for label, opener in (
            ("587/STARTTLS", lambda: smtplib.SMTP("smtp.gmail.com", 587, timeout=60)),
            ("465/SSL", lambda: smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)),
        ):
            try:
                with opener() as server:
                    if label.endswith("STARTTLS"):
                        server.starttls()
                    server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
                    server.send_message(msg)
                return
            except smtplib.SMTPAuthenticationError:
                raise
            except (smtplib.SMTPException, OSError) as e:
                last_error = e
                print(f"[WARN] e-mail attempt {attempt}/{rounds} via {label} failed: {e!r}")
        if attempt < rounds:
            time.sleep(delay_seconds)
    raise last_error

# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def process_fares(conn, origin, trip_type, fares, city_names, seen_keys):
    """Stores one origin/trip_type batch and returns the deals found in it.

    Nothing is marked as alerted here: that only happens after the e-mail was sent. `seen_keys`
    is shared by the whole run: alerts_sent is unique on (origin, destination, price), so the same
    key found as one_way and as return is reported once, as before."""
    deals = []
    batch_keys = set()  # same key twice inside this batch
    rows = []

    # Baselines are read once, BEFORE this batch is stored, so they reflect history only.
    baselines = get_baselines(conn, origin, trip_type)
    origin_name = ORIGINS.get(origin, city_names.get(origin, origin))

    for fare in fares:
        destination = fare["destination"]
        price = fare["price"]
        found_at = fare["found_at"]
        destination_name = fare.get("destination_name") or city_names.get(destination, destination)

        # Always store the observation — this is what builds the
        # baseline over time, so keep it even on the first (silent) runs.
        rows.append((origin, destination, price, trip_type, found_at,
                     origin_name, destination_name, fare.get("link")))

        sample_count, baseline = baselines.get(destination, (0, None))
        if sample_count < MIN_SAMPLES_FOR_BASELINE or baseline is None:
            continue  # not enough history yet for this route

        discount_pct = (1 - price / baseline) * 100
        saving_eur = baseline - price

        is_deal = (
            price <= baseline * DEAL_RATIO_THRESHOLD
            and saving_eur >= MIN_ABSOLUTE_SAVING_EUR
        )

        key = (origin, destination, price)
        if (is_deal and key not in seen_keys and key not in batch_keys
                and not already_alerted(conn, origin, destination, price)):
            batch_keys.add(key)
            deals.append({
                "origin": origin,
                "destination": destination,
                "origin_name": origin_name,
                "destination_name": destination_name,
                "price": price,
                "baseline": baseline,
                "discount_pct": discount_pct,
                "trip_type": trip_type,
                "link": fare.get("link"),
            })

    save_prices(conn, rows)
    return deals


def _recover_connection(conn):
    """After a DB error: roll back, or reconnect if the connection itself is gone."""
    try:
        if not conn.closed:
            conn.rollback()
            return conn
    except psycopg2.Error:
        pass
    return get_db_connection()


def deliver(send, errors):
    """Runs `send()` (an e-mail), prints a readable hint on failure and records it in `errors`.
    Returns True when the e-mail went out."""
    try:
        send()
    except smtplib.SMTPAuthenticationError as e:
        print(f"[ERROR] Gmail rejected the login: {e!r}")
        print("[ERROR] The app password is no longer valid (changing the Google password "
              "revokes all app passwords). Create a new one and update the "
              "GMAIL_APP_PASSWORD secret in GitHub -> Settings -> Secrets and variables -> Actions.")
        errors.append("Gmail login rejected (GMAIL_APP_PASSWORD invalid)")
    except (smtplib.SMTPException, OSError) as e:
        print(f"[ERROR] could not send the e-mail: {e!r}")
        if isinstance(e, smtplib.SMTPServerDisconnected):
            print("[ERROR] Gmail closed the connection during login. Usual causes: the app "
                  "password was revoked (Google password change), a temporary Google block "
                  "after failed logins, or GMAIL_ADDRESS does not match the account the app "
                  "password was created for. Create a NEW app password, update "
                  "GMAIL_APP_PASSWORD, and check GMAIL_ADDRESS.")
        errors.append(f"E-mail: {e!r}")
    else:
        return True
    return False


def send_test_email():
    msg = MIMEText("Test e-mail from the Flight Deal Watcher workflow.\n"
                   "If you can read this, GMAIL_ADDRESS / GMAIL_APP_PASSWORD / ALERT_TO work.")
    msg["Subject"] = "Flight Deal Watcher - test e-mail"
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = ALERT_TO
    _send_via_gmail(msg)


def main():
    # One broken origin, a changed API shape or a failing e-mail must not take the rest of
    # the run down with it. Problems are collected, printed at the end, and make the run
    # exit non-zero so the workflow still shows red (and GitHub sends its failure mail).
    errors = []
    run_started = time.monotonic()

    conn = get_db_connection()
    city_names = load_city_names()
    found_deals = []
    seen_keys = set()
    print(f"[TIME] database + city names ready after {time.monotonic() - run_started:.1f}s")

    jobs = [(o, t) for o in ORIGINS for t in ("one_way", "return")]
    jobs += [(o, RYANAIR_TRIP_TYPE) for o in RYANAIR_ORIGINS]

    for origin, trip_type in jobs:
        label = f"{origin} ({trip_type})"
        step_started = time.monotonic()
        try:
            if trip_type == RYANAIR_TRIP_TYPE:
                fares = fetch_ryanair_fares(origin)
            else:
                fares = fetch_cheapest_from_origin(origin, trip_type)
        except (requests.RequestException, ValueError, KeyError, AttributeError) as e:
            print(f"[WARN] fetch failed for {label}: {e!r}")
            errors.append(f"Fetch {label}: {e!r}")
            continue
        fetched_at = time.monotonic()

        try:
            batch_deals = process_fares(conn, origin, trip_type, fares, city_names, seen_keys)
            # Batch-commit once per origin/trip_type instead of once per
            # fare row — see the note in save_price() for why.
            conn.commit()
            print(f"[TIME] {label}: {len(fares)} fares, fetch {fetched_at - step_started:.1f}s, "
                  f"store {time.monotonic() - fetched_at:.1f}s")
        except psycopg2.Error as e:
            print(f"[ERROR] database error for {label}: {e!r}")
            errors.append(f"Database {label}: {e!r}")
            conn = _recover_connection(conn)
            continue
        found_deals.extend(batch_deals)
        # Only after a successful commit, so a database error does not hide these deals
        # from the other trip type's batch.
        seen_keys.update((d["origin"], d["destination"], d["price"]) for d in batch_deals)

    try:
        rss_matches = fetch_rss_deals(conn)
    except psycopg2.Error as e:
        print(f"[ERROR] database error while reading RSS state: {e!r}")
        errors.append(f"Database (RSS): {e!r}")
        conn = _recover_connection(conn)
        rss_matches = []

    if found_deals or rss_matches:
        if deliver(lambda: send_alert_email(found_deals, rss_matches), errors):
            # Only now are the deals / posts considered delivered. If the e-mail failed they stay
            # unmarked and are picked up again by the next run instead of being lost.
            try:
                for d in found_deals:
                    mark_alerted(conn, d["origin"], d["destination"], d["price"])
                for m in rss_matches:
                    mark_rss_entry_seen(conn, m["link"])
            except psycopg2.Error as e:
                print(f"[ERROR] e-mail sent, but could not record it: {e!r} (may be sent again)")
                errors.append(f"Database (mark sent): {e!r}")
            print(f"Sent alert with {len(found_deals)} price deal(s) and {len(rss_matches)} RSS match(es).")
    else:
        print("Nothing above threshold this run.")

    # Manual runs can ask for a test e-mail (workflow input "send_test_email"), so the Gmail
    # settings can be checked without waiting for a deal to turn up.
    if os.environ.get("SEND_TEST_EMAIL", "").strip().lower() in ("1", "true", "yes"):
        if deliver(send_test_email, errors):
            print(f"Test e-mail sent to {ALERT_TO}.")

    try:
        conn.close()
    except psycopg2.Error:
        pass

    print(f"[TIME] run finished after {time.monotonic() - run_started:.1f}s")
    if errors:
        print(f"\n{len(errors)} problem(s) in this run:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()