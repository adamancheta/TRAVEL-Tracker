"""Live prices for the 2027 trips, priced on every long weekend so the cheapest
lineup (which trip goes on which weekend) is chosen from current fares.

No paid APIs: flights are read straight from the public Google Flights results page
(the same page the booking links open), and buses from FlixBus's public search.
Everything is rechecked every SCRAPE_MINUTES. Requests go one at a time with a pause
between them; if Google starts refusing (HTTP 429, or an "unusual traffic" or "Verifying" page), checks
back off, doubling the wait up to 6 hours, instead of trying to get around the block.
"""
import base64, html, itertools, json, os, re, threading, time, urllib.parse, urllib.request
from datetime import date, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(ROOT, "trip-prices.json")
SCRAPE_MINUTES = float(os.environ.get("TRIPS_SCRAPE_MINUTES", 20))
PAUSE_SECONDS = 8          # between requests
MAX_BACKOFF = 6 * 3600
MANUAL_COOLDOWN = 5 * 60
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

WEEKENDS = [
    {"id": "mlk", "name": "MLK Day", "out": "2027-01-15", "back": "2027-01-18"},
    {"id": "pres", "name": "Presidents' Day", "out": "2027-02-12", "back": "2027-02-15"},
    {"id": "good", "name": "Good Friday", "out": "2027-03-25", "back": "2027-03-28"},
    {"id": "patriots", "name": "Patriots' Day", "out": "2027-04-16", "back": "2027-04-19"},
    {"id": "memorial", "name": "Memorial Day", "out": "2027-05-28", "back": "2027-05-31"},
]

BOSTON = "eeff627f-2fda-4e75-8468-783d47955b3a"
MONTREAL = "ed40f9b3-2cc3-4626-a951-834f789cf975"

# ground = everything except the main ticket (estimates from the plan).
DESTS = [
    {"id": "gua", "mode": "flight", "to": "GUA", "ground": 130},   # shuttles 30, 3 dorm nights 60, food 40
    {"id": "atl", "mode": "flight", "to": "ATL", "ground": 220},   # MARTA 10, 3 dorm nights 150, food 60
    {"id": "yul", "mode": "bus", "ground": 218, "ground_feb": 213}, # Mtl-Quebec bus 80, metro 10, 2 dorm nights 68 (Feb 63), food 60
    {"id": "sju", "mode": "flight", "to": "SJU", "ground": 174},   # airport 20, 3 dorm nights 84, food 70
]

_lock = threading.Lock()
_state = {"running": False, "last_manual": 0, "backoff": 0, "next": 0}


def get_json(url, params, timeout=120):
    with urllib.request.urlopen(url + "?" + urllib.parse.urlencode(params), timeout=timeout) as r:
        return json.load(r)


def load():
    try:
        with open(STORE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data.setdefault("cells", {})
    data.setdefault("last_check", None)
    data.setdefault("error", None)
    return data


def save(data):
    data = {k: v for k, v in data.items() if k in ("cells", "last_check", "error")}
    tmp = STORE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, STORE)


def future_weekends():
    return [w for w in WEEKENDS if date.fromisoformat(w["out"]) >= date.today()]


def ground(d, w):
    return d.get("ground_feb", d["ground"]) if w["out"][5:7] == "02" else d["ground"]


# ---- fetchers ---------------------------------------------------------------

class Blocked(Exception):
    pass


def gf_url(code, out, back):
    """Google Flights round-trip search BOS <-> code (same encoding Google uses in its own links)."""
    msg = (b"\x08\x1c\x10\x02"
           b"\x1a\x1e\x12\n" + out.encode() + b"j\x07\x08\x01\x12\x03BOSr\x07\x08\x01\x12\x03" + code.encode() +
           b"\x1a\x1e\x12\n" + back.encode() + b"j\x07\x08\x01\x12\x03" + code.encode() + b"r\x07\x08\x01\x12\x03BOS"
           b"@\x01H\x01p\x01\x98\x01\x01")
    tfs = base64.urlsafe_b64encode(msg).decode().rstrip("=")
    return f"https://www.google.com/travel/flights?tfs={tfs}&tfu=EgIIAQ&hl=en&gl=us&curr=USD"


LABEL = re.compile(r"From ([\d,]+) US dollars round trip total\. (Nonstop|(\d+) stops?) flight with (.+?)\. "
                   r"Leaves .+? at ([\d:]+\W?[AP]M) on .+? arrives at .+? at ([\d:]+\W?[AP]M) on .+?Total duration (?:(\d+) hr)? ?(?:(\d+) min)?")


def check_flight(d, w):
    url = gf_url(d["to"], w["out"], w["back"])
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            page = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (429, 503):
            raise Blocked(f"Google returned {e.code}")
        raise
    if "unusual traffic" in page or "/sorry/" in page or "Verifying your request" in page:
        raise Blocked("Google showed a verification page")
    fares = []
    for raw in re.findall(r'aria-label="(From [^"]*)"', page):
        m = LABEL.search(html.unescape(raw).replace("\u202f", " ").replace("\xa0", " "))
        if m:
            fares.append(m)
    if not fares:
        raise RuntimeError("no fares on the Google Flights page")
    m = min(fares, key=lambda m: int(m[1].replace(",", "")))
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))
    lvl = re.search(r"Prices are currently (low|typical|high)", text)
    when = re.search(r"The cheapest time to book is usually (.{3,60}?)(?: View| Track|$)", text)
    return {
        "price": int(m[1].replace(",", "")),
        "airline": m[4].replace(" and ", ", "),
        "stops": 0 if m[2] == "Nonstop" else int(m[3]),
        "minutes": int(m[7] or 0) * 60 + int(m[8] or 0),
        "dep": m[5].replace("\u202f", " "), "arr": m[6].replace("\u202f", " "),
        "level": lvl[1] if lvl else None,
        "book_when": when[1].strip() if when else None,
        "typical": None, "flights": None,
        "url": url,
    }


def bus_leg(frm, to, day, evening):
    r = get_json("https://global.api.flixbus.com/search/service/v4/search", {
        "from_city_id": frm, "to_city_id": to,
        "departure_date": datetime.fromisoformat(day).strftime("%d.%m.%Y"),
        "products": '{"adult":1}', "currency": "USD", "locale": "en_US",
        "search_by": "cities", "include_after_midnight_rides": 1,
    }, 30)
    rides = [x for t in r.get("trips", []) for x in t.get("results", {}).values()
             if x.get("status") == "available" and x.get("price", {}).get("total")
             and x["departure"]["date"][:10] == day]
    # Overnight bus: latest departure that day, so no hostel night is needed.
    late = [x for x in rides if x["departure"]["date"][11:16] >= evening]
    if not late:
        raise RuntimeError(f"no evening bus on {day}")
    x = max(late, key=lambda x: x["departure"]["date"])
    return {"time": x["departure"]["date"][11:16], "arrive": x["arrival"]["date"][:16], "price": x["price"]["total"]}


def check_bus(d, w):
    legs = [bus_leg(BOSTON, MONTREAL, w["out"], "20:00"), bus_leg(MONTREAL, BOSTON, w["back"], "20:00")]
    return {"price": round(sum(l["price"] for l in legs), 2), "legs": legs, "airline": "FlixBus", "stops": 0}


# ---- lineup -----------------------------------------------------------------

def lineup(cells):
    """Cheapest assignment of trips to weekends (one trip per weekend)."""
    wks = future_weekends()
    cost = {}
    for d in DESTS:
        for w in wks:
            c = cells.get(f"{d['id']}:{w['id']}") or {}
            if c.get("price") is not None:
                cost[d["id"], w["id"]] = c["price"] + ground(d, w)
    dests = [d["id"] for d in DESTS if any((d["id"], w["id"]) in cost for w in wks)]
    best = None
    for perm in itertools.permutations([w["id"] for w in wks], len(dests)):
        pairs = list(zip(dests, perm))
        if all(p in cost for p in pairs):
            total = sum(cost[p] for p in pairs)
            if best is None or total < best[0]:
                best = (total, pairs)
    return {"total": round(best[0]), "picks": {d: w for d, w in best[1]}} if best else {"total": None, "picks": {}}


# ---- runner -----------------------------------------------------------------

def store(cells, cid, r, now):
    c = cells.setdefault(cid, {"history": []})
    c.update(r, error=None, checked=now)
    c["low"] = min(c.get("low") or r["price"], r["price"])
    c["history"] = (c["history"] + [[now, r["price"]]])[-60:]


def run_check(manual=False):
    with _lock:
        if _state["running"]:
            return "busy"
        if manual and time.time() - _state["last_manual"] < MANUAL_COOLDOWN:
            return "cooldown"
        _state["running"] = True
        if manual:
            _state["last_manual"] = time.time()
    data = load()
    cells = data["cells"]
    now = lambda: datetime.now().isoformat(timespec="minutes")
    try:
        wks = future_weekends()
        picks = lineup(cells)["picks"]
        # Current lineup first, so the most useful prices refresh first.
        jobs = sorted(((d, w) for d in DESTS for w in wks), key=lambda dw: picks.get(dw[0]["id"]) != dw[1]["id"])
        data["error"] = None
        for d, w in jobs:
            cid = f"{d['id']}:{w['id']}"
            try:
                store(cells, cid, check_bus(d, w) if d["mode"] == "bus" else check_flight(d, w), now())
            except Blocked as e:
                _state["backoff"] = min(max(_state["backoff"] * 2, SCRAPE_MINUTES * 60 * 2), MAX_BACKOFF)
                data["error"] = f"blocked: {e}; retrying in {round(_state['backoff'] / 60)} min"
                break
            except Exception as e:
                c = cells.setdefault(cid, {"history": []})
                c["error"] = str(e)[:200]
            data["last_check"] = now()
            save(data)
            time.sleep(PAUSE_SECONDS)
        else:
            _state["backoff"] = 0
        return "ok"
    finally:
        _state["next"] = time.time() + (_state["backoff"] or SCRAPE_MINUTES * 60)
        save(data)
        _state["running"] = False


def status():
    data = load()
    data["running"] = _state["running"]
    data["lineup"] = lineup(data["cells"])
    data["weekends"] = WEEKENDS
    data["ground"] = {d["id"]: {w["id"]: ground(d, w) for w in WEEKENDS} for d in DESTS}
    data["every_minutes"] = SCRAPE_MINUTES
    data["next_check"] = datetime.fromtimestamp(_state["next"]).isoformat(timespec="minutes") if _state["next"] else None
    return data


def start_background():
    def loop():
        while True:
            run_check()
            while time.time() < _state["next"]:
                time.sleep(15)
    threading.Thread(target=loop, daemon=True).start()


if __name__ == "__main__":
    print(run_check())
    print(json.dumps(status()["lineup"]))
