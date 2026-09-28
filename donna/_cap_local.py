"""Real local info, fetched live on every call (never from memory):

    weather(location, days, day)          National Weather Service (api.weather.gov)
                                          + Open-Meteo, both free, no key
    places_search(query, near, open_at)   Google Places API (New) when a key is set,
                                          else live Google Maps in headless Chrome
    place_details(name, near)             one place: weekly hours, address, phone, site
    directions(origin, destination, mode) Google Maps (headless; walking/driving/
                                          bicycling/transit), OSRM fallback

Every result starts with where it came from and when it was fetched, so the
chat brain can answer from it (and say it couldn't verify when a call fails).

Google Maps API key (optional, makes places faster and sturdier): env
GOOGLE_MAPS_API_KEY or the file data/donna/google_maps_api_key.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import urllib.parse

import requests

UA = "Donna-assistant/1.0 (personal assistant)"
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36")
_HERE_BASE = {"", "here", "me", "near me", "nearby", "campus", "home"}


def home() -> tuple:
    """The saved default place: (name, lat, lon) from env DONNA_HOME_LOCATION
    ("name;lat;lon") or settings.home_location {"name", "lat", "lon"}.
    Raises LookupError when none is set (`python -m donna onboard` asks)."""
    env = (os.environ.get("DONNA_HOME_LOCATION") or "").strip()
    if env:
        try:
            name, lat, lon = [x.strip() for x in env.rsplit(";", 2)]
            return name, float(lat), float(lon)
        except ValueError:
            pass
    try:
        from . import settings
        h = settings.Settings.load().home_location or {}
        if h.get("name") and h.get("lat") is not None and h.get("lon") is not None:
            return str(h["name"]), float(h["lat"]), float(h["lon"])
    except Exception:
        pass
    raise LookupError("no default location is set: say where you are, or set "
                      "home_location in data/donna/config.json")


def default_city() -> str:
    """"City, ST" of the default place (its last two comma parts), or ""."""
    try:
        name = home()[0]
    except LookupError:
        return ""
    parts = [p.strip() for p in name.split(",") if p.strip()]
    return ", ".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")


def here_words() -> set:
    """Words that mean the default place: "near me", "campus", its name..."""
    out = set(_HERE_BASE)
    try:
        name = home()[0].lower()
    except LookupError:
        return out
    parts = [p.strip() for p in name.split(",") if p.strip()]
    out.add(name)
    if parts:
        out.add(parts[0])
        out.add(", ".join(parts[-2:]))
        out.add(parts[-2] if len(parts) >= 2 else parts[0])
    return out


class _HereSet:
    """`x in _HERE`, evaluated against the current settings."""

    def __contains__(self, item) -> bool:
        return item in here_words()


_HERE = _HereSet()
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _now() -> dt.datetime:
    return dt.datetime.now().replace(microsecond=0)


def stamp(now: dt.datetime | None = None) -> str:
    n = now or _now()
    return n.strftime("%-I:%M %p %a %b %-d, %Y").replace(":00 ", " ")


def maps_key() -> str:
    k = (os.environ.get("GOOGLE_MAPS_API_KEY") or "").strip()
    if k:
        return k
    try:
        from .settings import data_root
        with open(os.path.join(data_root(), "google_maps_api_key")) as f:
            return f.read().strip()
    except (OSError, ImportError):
        return ""


# ---------------------------------------------------------------- geocoding
def geocode(q: str) -> tuple[str, float, float]:
    """'' / 'here' / the home place -> the default; 'lat,lon'; else Nominatim, then Open-Meteo."""
    s = " ".join(str(q or "").split())
    if s.lower() in _HERE:
        return home()
    m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$", s)
    if m:
        return s, float(m.group(1)), float(m.group(2))
    city = default_city()
    tries = [s] + ([f"{s}, {city}"] if "," not in s and city else [])
    for t in tries:
        try:
            r = requests.get("https://nominatim.openstreetmap.org/search",
                             params={"q": t, "format": "json", "limit": 1},
                             headers={"User-Agent": UA}, timeout=15)
            js = r.json() if r.ok else []
            if js:
                return js[0].get("display_name", t)[:90], float(js[0]["lat"]), float(js[0]["lon"])
        except (requests.RequestException, ValueError):
            pass
    try:
        name = s.split(",")[0]
        r = requests.get("https://geocoding-api.open-meteo.com/v1/search",
                         params={"name": name, "count": 1, "language": "en"}, timeout=15)
        res = (r.json() or {}).get("results") or []
        if res:
            g = res[0]
            label = ", ".join(x for x in (g.get("name"), g.get("admin1"), g.get("country_code")) if x)
            return label, float(g["latitude"]), float(g["longitude"])
    except (requests.RequestException, ValueError):
        pass
    raise LookupError(f"couldn't find a place called '{s}'")


# ------------------------------------------------------------------ weather
WMO = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
       51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
       61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
       71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers",
       81: "showers", 82: "heavy showers", 85: "snow showers", 86: "heavy snow showers",
       95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with hail"}


def target_dates(day: str, now: dt.datetime | None = None) -> set | None:
    """'weekend' / 'saturday' / 'tomorrow' / '2026-10-03' / 'this week' -> dates; '' -> None (all)."""
    s = str(day or "").strip().lower()
    today = (now or _now()).date()
    if not s or s in ("week", "this week", "next 7 days", "all"):
        return None
    if s in ("today", "tonight", "now"):
        return {today}
    if s in ("tomorrow", "tmrw", "tmr"):
        return {today + dt.timedelta(days=1)}
    if "weekend" in s:
        wd = today.weekday()
        if "next" in s:
            sat = today + dt.timedelta(days=(5 - wd) % 7 + 7)
        elif wd == 6:
            return {today}
        else:
            sat = today + dt.timedelta(days=(5 - wd) % 7)
        # Friday night counts as the weekend too.
        return {sat - dt.timedelta(days=1), sat, sat + dt.timedelta(days=1)}
    m = re.match(r"^\d{4}-\d\d-\d\d", s)
    if m:
        return {dt.date.fromisoformat(m.group(0))}
    for i, w in enumerate(WEEKDAYS):
        if s.startswith(w[:3]):
            return {today + dt.timedelta(days=(i - today.weekday()) % 7)}
    return None


def _nws(lat: float, lon: float) -> dict:
    h = {"User-Agent": UA, "Accept": "application/geo+json"}
    pt = requests.get(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}", headers=h, timeout=20)
    pt.raise_for_status()
    props = pt.json()["properties"]
    fc = requests.get(props["forecast"], headers=h, timeout=25)
    fc.raise_for_status()
    fp = fc.json()["properties"]
    alerts = []
    try:
        al = requests.get("https://api.weather.gov/alerts/active", params={"point": f"{lat:.4f},{lon:.4f}"},
                          headers=h, timeout=15)
        alerts = [f["properties"].get("headline") or f["properties"].get("event")
                  for f in al.json().get("features", [])][:3]
    except Exception:
        pass
    rel = (props.get("relativeLocation") or {}).get("properties") or {}
    return {"place": ", ".join(x for x in (rel.get("city"), rel.get("state")) if x),
            "updated": fp.get("updateTime") or fp.get("generatedAt") or "",
            "periods": fp.get("periods") or [], "alerts": alerts}


def _open_meteo(lat: float, lon: float, days: int) -> dict:
    r = requests.get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": max(1, min(16, days)),
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "precipitation_unit": "inch",
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "precipitation_sum,wind_speed_10m_max,sunrise,sunset"}, timeout=20)
    r.raise_for_status()
    return r.json()


def _iso_local(s: str) -> str:
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone().strftime("%-I:%M %p %a %b %-d")
    except ValueError:
        return s


def weather(location: str = "", days: int = 7, day: str = "") -> str:
    now = _now()
    label, lat, lon = geocode(location)
    want = target_dates(day, now)
    days = max(1, min(16, int(days or 7)))
    if want:
        days = max(days, (max(want) - now.date()).days + 1)
    out, errors = [], []

    try:
        nws = _nws(lat, lon)
        periods = []
        for p in nws["periods"]:
            d = dt.datetime.fromisoformat(p["startTime"]).date()
            if (want and d not in want) or (not want and (d - now.date()).days >= days):
                continue
            pop = (p.get("probabilityOfPrecipitation") or {}).get("value")
            periods.append(f"- {p['name']} ({d:%a %b %-d}): {p['temperature']}°{p.get('temperatureUnit', 'F')}"
                           f", {p.get('shortForecast', '')}" + (f", {pop}% chance of precip" if pop else "")
                           + f", wind {p.get('windSpeed', '')} {p.get('windDirection', '')}".rstrip()
                           + f". {p.get('detailedForecast', '')}")
        out.append(f"National Weather Service forecast for {nws['place'] or label} "
                   f"(issued {_iso_local(nws['updated'])}):")
        out += periods or ["- (no NWS periods for those dates: the NWS forecast only covers the next ~7 days)"]
        if nws["alerts"]:
            out.append("Active NWS alerts: " + " | ".join(a for a in nws["alerts"] if a))
    except Exception as e:
        errors.append(f"NWS: {e}")

    try:
        om = _open_meteo(lat, lon, days)
        cur = om.get("current") or {}
        dl = om.get("daily") or {}
        rows = []
        for i, ds in enumerate(dl.get("time") or []):
            d = dt.date.fromisoformat(ds)
            if want and d not in want:
                continue
            g = lambda k: (dl.get(k) or [None] * (i + 1))[i]
            rows.append(f"- {d:%a %b %-d}: high {round(g('temperature_2m_max'))}°F / low "
                        f"{round(g('temperature_2m_min'))}°F, {WMO.get(g('weather_code'), 'code ' + str(g('weather_code')))}"
                        f", {g('precipitation_probability_max')}% max precip chance ({g('precipitation_sum')} in)"
                        f", wind up to {round(g('wind_speed_10m_max'))} mph")
        out.append(("" if not out else "\n") + "Open-Meteo daily model forecast (second source):")
        if cur and (not want or now.date() in want):
            out.append(f"- Right now: {round(cur['temperature_2m'])}°F (feels {round(cur['apparent_temperature'])}°F), "
                       f"{WMO.get(cur.get('weather_code'), '')}, wind {round(cur['wind_speed_10m'])} mph, "
                       f"humidity {cur.get('relative_humidity_2m')}%")
        out += rows or ["- (no days in range; Open-Meteo covers the next 16 days)"]
    except Exception as e:
        errors.append(f"Open-Meteo: {e}")

    if not out:
        raise RuntimeError("both weather services failed (" + "; ".join(errors) + ")")
    head = (f"LIVE WEATHER for {label} ({lat:.3f}, {lon:.3f}), fetched {stamp(now)}"
            + (f", for: {day}" if day else "") + ".")
    tail = ("\nForecasts beyond ~3 days change; say it's a forecast." +
            (f"\n(Partial: {'; '.join(errors)})" if errors else ""))
    return head + "\n" + "\n".join(out) + tail


# ------------------------------------------------------------ opening hours
def _clock(t: str, mer: str) -> int:
    m = re.match(r"^\s*(\d{1,2})(?::(\d\d))?\s*$", t)
    if not m:
        raise ValueError(t)
    h, mi = int(m.group(1)) % 12, int(m.group(2) or 0)
    if mer.upper() == "PM":
        h += 12
    return h * 60 + mi


def parse_ranges(text: str) -> list[tuple[int, int]]:
    """'11 AM–3 AM' / '11 AM–2 PM, 5–10 PM' / 'Open 24 hours' / 'Closed' ->
    [(start_min, end_min)] with end past 1440 when it runs past midnight."""
    s = (text or "").replace("\u202f", " ").replace("\u2009", " ").replace("\u2013", "-") \
        .replace("\u2014", "-").replace(" to ", "-").strip()
    s = re.sub(r"(AM|PM)(?=\s*\d)", r"\1, ", s)       # '7 AM–2 PM5–11 PM' glued ranges
    low = s.lower()
    if "24 hours" in low:
        return [(0, 1440)]
    if not s or low.startswith("closed"):
        return []
    out = []
    for part in re.split(r"[,;]", s):
        m = re.match(r"^\s*(\d{1,2}(?::\d\d)?)\s*(AM|PM)?\s*-\s*(\d{1,2}(?::\d\d)?)\s*(AM|PM)\s*$", part, re.I)
        if not m:
            continue
        a_mer = m.group(2) or m.group(4)
        a, b = _clock(m.group(1), a_mer), _clock(m.group(3), m.group(4))
        if not m.group(2) and a > b:          # '11-2 PM' means 11 AM
            a = _clock(m.group(1), "AM")
        if b <= a:
            b += 1440
        out.append((a, b))
    return out


def open_at(weekly: dict, when: dt.datetime) -> bool | None:
    """weekly: {'monday': '11 AM–3 AM', ...}. None when the hours are unknown."""
    if not weekly:
        return None
    wd = when.weekday()
    t = when.hour * 60 + when.minute
    known = True
    for back, day in ((0, WEEKDAYS[wd]), (1, WEEKDAYS[(wd - 1) % 7])):
        if day not in weekly:
            known = False
            continue
        for a, b in parse_ranges(weekly[day]):
            if a <= t + back * 1440 < b:
                return True
    # 'Closed' needs both that day and the night before (late hours spill over).
    return False if known else None


def parse_open_at(s: str, now: dt.datetime | None = None) -> dt.datetime | None:
    s = str(s or "").strip()
    if not s:
        return None
    now = now or _now()
    if s.lower() in ("now", "right now", "open now"):
        return now
    from ._cap_notes import parse_when
    d = parse_when(s, now)
    if d is None:
        raise ValueError(f"couldn't understand the time '{s}' (try '2am', 'saturday 11pm', '2026-10-03 02:00')")
    # 'tonight 2am' / '2am' asked in the evening: the coming small hours.
    if d < now - dt.timedelta(hours=1):
        d += dt.timedelta(days=1)
    return d


# ------------------------------------------------------ Google Maps (headless)
_NOISE = {"order online", "reserve a table", "directions", "website", "call", "share", "save",
          "nearby", "send to phone", "menu", "book online", "get tickets", "view prices"}


def _hours_js() -> str:
    return r"""() => {
      const out = {name: (document.querySelector('h1')||{}).innerText || '', hours: {}, items: {}};
      for (const tr of document.querySelectorAll('table tr')) {
        const td = tr.querySelectorAll('td');
        if (td.length < 2) continue;
        const day = td[0].innerText.split('\n')[0].replace(/\(.*\)/, '').trim().toLowerCase();
        const lis = [...td[1].querySelectorAll('li')].map(l => l.innerText.trim()).filter(Boolean);
        const val = (lis.length ? lis : td[1].innerText.split('\n'))
                    .filter(x => /\d|closed|24 hours/i.test(x)).join(', ');
        if (/^(mon|tues|wednes|thurs|fri|satur|sun)day$/.test(day) && !(day in out.hours)) out.hours[day] = val;
      }
      for (const e of document.querySelectorAll('[data-item-id]')) {
        const id = e.getAttribute('data-item-id');
        const lab = (e.getAttribute('aria-label') || e.innerText || '').replace(/\s+/g, ' ').trim();
        if (/^(address|authority|phone|locatedin)/.test(id)) out.items[id.split(':')[0]] = lab;
      }
      const labels = [...document.querySelectorAll('[aria-label]')].map(e => e.getAttribute('aria-label') || '');
      out.rating = labels.find(a => /^\d(\.\d)? stars?\b/i.test(a.trim())) || '';
      out.reviews = labels.find(a => /^[\d,]+ reviews?$/i.test(a.trim())) || '';
      const cat = document.querySelector('button[jsaction*="category"]');
      out.category = cat ? cat.innerText : '';
      const ohb = document.querySelector('[data-item-id="oh"]');
      const oh = ohb ? ohb.getAttribute('aria-label') :
                 [...document.querySelectorAll('[aria-label]')].map(e => e.getAttribute('aria-label'))
                 .find(a => /^(Open ·|Open 24|Closed|Closes|Opens|Temporarily|Permanently)/.test(a || '') && a.length < 120);
      out.status = (oh || '').replace(/\s*·\s*See more hours/i, '');
      out.url = location.href;
      return out;
    }"""


async def _read_place(pg) -> dict:
    """A place page -> name, weekly hours, address, phone, site, rating, status.
    Places with several hour types (drive-thru, delivery) hide the week behind a
    'See more hours' panel that only shows today: then hours cover today only."""
    import asyncio
    week = "() => document.querySelectorAll('table tr td').length >= 14"
    try:
        await pg.wait_for_function(week, timeout=6000)
    except Exception:
        pass
    d = await pg.evaluate(_hours_js())
    for _ in range(2):
        # Google sometimes renders just today's row; a reload usually gives the week.
        if len(d.get("hours") or {}) >= 7 or not d.get("hours"):
            break
        await pg.reload(wait_until="domcontentloaded")
        try:
            await pg.wait_for_selector("h1", timeout=15000)
            await pg.wait_for_function(week, timeout=8000)
        except Exception:
            pass
        d = {**d, **{k: v for k, v in (await pg.evaluate(_hours_js())).items() if v}}
    if len(d.get("hours") or {}) < 7:
        btn = await pg.query_selector('[data-item-id="oh"]')
        if btn:
            try:
                await btn.click()
                await pg.wait_for_selector("table tr td", timeout=6000, state="attached")
                await asyncio.sleep(0.8)
                more = await pg.evaluate(_hours_js())
                d["hours"] = {**(more.get("hours") or {}), **(d.get("hours") or {})}
            except Exception:
                pass
    d["partial_hours"] = 0 < len(d.get("hours") or {}) < 7
    return d


_LIST_JS = r"""() => [...document.querySelectorAll('div[role="feed"] div[role="article"]')].map(a => {
      const link = a.querySelector('a[href*="/maps/place/"]');
      const st = a.querySelector('[role="img"][aria-label*="star" i]');
      return {name: a.getAttribute('aria-label') || (link && link.getAttribute('aria-label')) || '',
              href: link ? link.href : '', rating: st ? st.getAttribute('aria-label') : '',
              text: a.innerText};
    })"""


def _tz() -> str:
    try:
        from . import settings
        return settings.Settings.load().quiet_tz or "America/New_York"
    except Exception:
        return "America/New_York"


async def _gm_open(pw):
    try:
        b = await pw.chromium.launch(channel="chrome", headless=True,
                                     args=["--disable-blink-features=AutomationControlled"])
    except Exception:
        b = await pw.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
    ctx = await b.new_context(locale="en-US", user_agent=BROWSER_UA, viewport={"width": 1280, "height": 900},
                              timezone_id=_tz())
    return b, ctx


def _clean_list_item(it: dict) -> dict:
    lines = [ln.strip() for ln in (it.get("text") or "").split("\n")]
    lines = [ln for ln in lines if ln and ln.lower() not in _NOISE and ln != it.get("name")]
    rating = ""
    m = re.search(r"([\d.]+) stars?(?: ([\d,]+) reviews?)?", it.get("rating") or "", re.I)
    if m:
        rating = m.group(1) + (f" ({m.group(2)} reviews)" if m.group(2) else "")
    status = next((ln for ln in lines if re.match(r"^(Open|Closed|Closes|Opens|Temporarily|Permanently)", ln)), "")
    info = next((ln for ln in lines if "·" in ln and ln is not status), "")
    blurb = next((ln for ln in lines if ln not in (status, info) and not re.match(r"^[\d.]+(\s*\([\d,]+\))?$", ln)
                  and len(ln) > 12), "")
    info = re.sub(r"[\ue000-\uf8ff]", "", info)
    return {"name": it.get("name", "").strip(), "rating": rating, "info": re.sub(r"\s*·\s*·\s*", " · ", info),
            "status": status.replace(" ⋅ ", " · "), "blurb": blurb, "href": it.get("href", ""),
            "sponsored": "Sponsored" in (it.get("text") or "")}


async def _gm_search(query: str, lat: float, lon: float, limit: int, details_for: int) -> dict:
    from playwright.async_api import async_playwright
    import asyncio
    url = (f"https://www.google.com/maps/search/{urllib.parse.quote(query)}/@{lat},{lon},14z?hl=en")
    async with async_playwright() as pw:
        b, ctx = await _gm_open(pw)
        try:
            pg = await ctx.new_page()
            await pg.goto(url, wait_until="domcontentloaded", timeout=45000)
            await pg.wait_for_selector('div[role="feed"], h1', timeout=25000)
            await asyncio.sleep(2.5)
            if not await pg.query_selector('div[role="feed"]'):
                # Google jumped straight to one place.
                return {"single": await _read_place(pg), "items": []}
            feed = await pg.query_selector('div[role="feed"]')
            for _ in range(4 if limit > 8 else 2):
                await feed.evaluate("e => e.scrollBy(0, 3000)")
                await asyncio.sleep(1.2)
            items = [_clean_list_item(i) for i in await pg.evaluate(_LIST_JS)]
            items = [i for i in items if i["name"] and not i["sponsored"]]
            seen, uniq = set(), []
            for i in items:
                if i["name"] not in seen:
                    seen.add(i["name"])
                    uniq.append(i)
            items = uniq[:max(limit, details_for)]

            async def detail(it):
                p2 = await ctx.new_page()
                try:
                    await p2.goto(it["href"] + ("&" if "?" in it["href"] else "?") + "hl=en",
                                  wait_until="domcontentloaded", timeout=40000)
                    await p2.wait_for_selector("h1", timeout=20000)
                    try:
                        await p2.wait_for_selector("table tr td", timeout=6000, state="attached")
                    except Exception:
                        pass
                    it["details"] = await _read_place(p2)
                except Exception as e:
                    it["details_error"] = str(e).split("\n")[0][:120]
                finally:
                    await p2.close()

            if details_for:
                sem = asyncio.Semaphore(5)

                async def guarded(it):
                    async with sem:
                        await detail(it)
                await asyncio.gather(*(guarded(i) for i in items[:details_for]))
            return {"items": items}
        finally:
            await b.close()


def _run(coro):
    """Run a coroutine to completion, even when called from inside an event loop."""
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        return ex.submit(asyncio.run, coro).result()


def _fmt_weekly(hours: dict) -> str:
    if not hours:
        return ""
    hours = {k: " ".join(v.replace("\u202f", " ").split()) for k, v in hours.items()}
    if len(hours) < 7:
        return "; ".join(f"{d[:3].title()} {hours[d]}" for d in WEEKDAYS if d in hours) + \
            " (other days not listed)"
    vals = [hours.get(d, "?") for d in WEEKDAYS]
    if len(set(vals)) == 1:
        return f"every day {vals[0]}"
    return "; ".join(f"{d[:3].title()} {hours.get(d, '?')}" for d in WEEKDAYS)


def _fmt_details(d: dict) -> list[str]:
    out = []
    it = d.get("items") or {}
    if it.get("address"):
        out.append("  " + it["address"])
    if d.get("hours"):
        out.append(("  Today's hours only (Google lists several hour types): " if d.get("partial_hours")
                    else "  Hours (Google Maps): ") + _fmt_weekly(d["hours"]))
    if it.get("phone"):
        out.append("  " + it["phone"])
    if it.get("authority"):
        out.append("  " + it["authority"])
    return out


# ----------------------------------------------------- Google Places API (key)
_PRICE = {"PRICE_LEVEL_INEXPENSIVE": "$", "PRICE_LEVEL_MODERATE": "$$", "PRICE_LEVEL_EXPENSIVE": "$$$",
          "PRICE_LEVEL_VERY_EXPENSIVE": "$$$$"}


def _api_weekly(place: dict) -> dict:
    """Places API regularOpeningHours.weekdayDescriptions -> {'monday': '11 AM–3 AM'}."""
    out = {}
    for line in (place.get("regularOpeningHours") or {}).get("weekdayDescriptions") or []:
        day, _, val = line.partition(":")
        if day.strip().lower() in WEEKDAYS:
            out[day.strip().lower()] = val.strip()
    return out


def _places_api(key: str, query: str, lat: float, lon: float, limit: int, open_now: bool) -> list[dict]:
    body = {"textQuery": query, "maxResultCount": max(1, min(20, limit)),
            "locationBias": {"circle": {"center": {"latitude": lat, "longitude": lon}, "radius": 8000.0}}}
    if open_now:
        body["openNow"] = True
    r = requests.post("https://places.googleapis.com/v1/places:searchText", json=body, timeout=25, headers={
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.rating,places.userRatingCount,"
                            "places.currentOpeningHours.openNow,places.regularOpeningHours.weekdayDescriptions,"
                            "places.priceLevel,places.googleMapsUri,places.primaryTypeDisplayName,"
                            "places.nationalPhoneNumber,places.websiteUri,places.businessStatus"})
    if r.status_code != 200:
        raise RuntimeError(f"Places API {r.status_code}: {r.text[:200]}")
    out = []
    for p in r.json().get("places") or []:
        now_open = (p.get("currentOpeningHours") or {}).get("openNow")
        out.append({"name": (p.get("displayName") or {}).get("text", ""),
                    "rating": f"{p['rating']} ({p.get('userRatingCount', 0)} reviews)" if p.get("rating") else "",
                    "info": " · ".join(x for x in ((p.get("primaryTypeDisplayName") or {}).get("text", ""),
                                                   _PRICE.get(p.get("priceLevel"), ""),
                                                   p.get("formattedAddress", "")) if x),
                    "status": {True: "Open now", False: "Closed now"}.get(now_open, ""),
                    "href": p.get("googleMapsUri", ""), "blurb": "",
                    "details": {"hours": _api_weekly(p), "items": {
                        "phone": p.get("nationalPhoneNumber", ""),
                        "authority": p.get("websiteUri", "")}},
                    "closed_for_good": p.get("businessStatus") == "CLOSED_PERMANENTLY"})
    return out


# ---------------------------------------------------------------- places
def places_search(query: str, near: str = "", open_at_time: str = "", limit: int = 8) -> str:
    now = _now()
    limit = max(1, min(15, int(limit or 8)))
    label, lat, lon = geocode(near)
    when = parse_open_at(open_at_time, now)
    q = query.strip()
    if near.strip().lower() not in _HERE and near.strip().lower() not in q.lower():
        q = f"{q} near {near.strip()}"
    key = maps_key()
    source = "Google Places API" if key else "Google Maps (live page)"
    if key:
        items = _places_api(key, q, lat, lon, 20 if when else limit,
                            open_now=bool(when and abs((when - now).total_seconds()) < 600))
        single = None
    else:
        res = _run(_gm_search(q, lat, lon, limit, details_for=min(12, limit + 4) if when else 0))
        items, single = res.get("items") or [], res.get("single")
    head = f"LIVE {source} results for '{q}' around {label}, fetched {stamp(now)}."
    if single:
        return head + "\nGoogle went straight to one place:\n" + _fmt_place(single, when)
    if not items:
        return head + "\nNo places found."
    lines = [head]
    if when:
        lines.append(f"Checked against each place's weekly hours for {when:%a %b %-d %-I:%M %p}:")
        opened, closed, unknown = [], [], []
        for it in items:
            st = open_at((it.get("details") or {}).get("hours") or {}, when)
            (opened if st else closed if st is False else unknown).append(it)
        for it in opened[:limit]:
            lines.append(_fmt_item(it, True))
        if not opened:
            lines.append("- None of these are open then, per their Google hours.")
        if closed:
            lines.append("Closed at that time: " + ", ".join(i["name"] for i in closed[:10]))
        if unknown:
            lines.append("Hours not listed/couldn't be read (don't claim these are open): "
                         + ", ".join(i["name"] for i in unknown[:8]))
    else:
        lines.append("Status lines are Google's live 'open now' info as of the fetch time.")
        for it in items[:limit]:
            lines.append(_fmt_item(it, bool(key)))
    lines.append("Only state hours/ratings shown above; anything else (prices, menus, stock) isn't verified.")
    return "\n".join(lines)


def _fmt_item(it: dict, with_details: bool) -> str:
    bits = [f"- {it['name']}"]
    if it.get("rating"):
        bits.append(f"  rating {it['rating']}")
    if it.get("info"):
        bits.append(f"  {it['info']}")
    if it.get("status"):
        bits.append(f"  now: {it['status']}")
    if it.get("blurb"):
        bits.append(f"  ({it['blurb']})")
    out = [" |".join(bits)]
    if with_details and it.get("details"):
        out += _fmt_details(it["details"])
    if it.get("closed_for_good"):
        out.append("  PERMANENTLY CLOSED")
    return "\n".join(out)


def _fmt_place(d: dict, when: dt.datetime | None = None) -> str:
    lines = [f"- {d.get('name', '')}"]
    for k in ("category", "rating", "reviews", "status"):
        if d.get(k):
            lines.append(f"  {k}: {d[k]}")
    lines += _fmt_details(d)
    if when and d.get("hours"):
        st = open_at(d["hours"], when)
        lines.append(f"  open at {when:%a %-I:%M %p}? " + {True: "yes", False: "no", None: "unknown"}[st])
    if not d.get("hours"):
        lines.append("  (Google Maps lists no hours for it: don't state any.)")
    lines.append(f"  {d.get('url', '')[:200]}")
    return "\n".join(lines)


def place_details(name: str, near: str = "", open_at_time: str = "") -> str:
    now = _now()
    label, lat, lon = geocode(near)
    when = parse_open_at(open_at_time, now)
    q = name.strip()
    if near.strip() and near.strip().lower() not in _HERE:
        q = f"{q}, {near.strip()}"
    elif "," not in q and default_city():
        q = f"{q}, {default_city()}"
    key = maps_key()
    if key:
        items = _places_api(key, q, lat, lon, 1, False)
        if not items:
            return f"Google Places API found nothing for '{q}' (fetched {stamp(now)})."
        it = items[0]
        d = {"name": it["name"], "rating": it["rating"], "category": it["info"], "status": it["status"],
             "hours": it["details"]["hours"], "items": it["details"]["items"], "url": it["href"]}
        return f"LIVE Google Places API details, fetched {stamp(now)}:\n" + _fmt_place(d, when)
    res = _run(_gm_search(q, lat, lon, 1, details_for=1))
    d = res.get("single") or ((res.get("items") or [{}])[0].get("details"))
    if not d:
        return f"Google Maps found nothing for '{q}' (fetched {stamp(now)})."
    return f"LIVE Google Maps details for '{q}', fetched {stamp(now)}:\n" + _fmt_place(d, when)


# ------------------------------------------------------------- directions
MODES = {"walk": "walking", "walking": "walking", "foot": "walking", "drive": "driving", "driving": "driving",
         "car": "driving", "bike": "bicycling", "bicycle": "bicycling", "bicycling": "bicycling",
         "cycling": "bicycling", "transit": "transit", "bus": "transit", "public transit": "transit"}


def _anchor(s: str) -> str:
    s = " ".join(str(s or "").split())
    if s.lower() in _HERE:
        return home()[0]
    city = default_city()
    return s if ("," in s or re.search(r"\b[A-Z]{2}\b|\d{5}", s) or not city) else f"{s}, {city}"


async def _gm_directions(origin: str, dest: str, mode: str) -> dict:
    from playwright.async_api import async_playwright
    import asyncio
    url = "https://www.google.com/maps/dir/?api=1&hl=en&" + urllib.parse.urlencode(
        {"origin": origin, "destination": dest, "travelmode": mode})
    async with async_playwright() as pw:
        b, ctx = await _gm_open(pw)
        try:
            pg = await ctx.new_page()
            await pg.goto(url, wait_until="domcontentloaded", timeout=45000)
            text = ""
            for _ in range(25):
                await asyncio.sleep(1)
                main = await pg.query_selector('div[role="main"]') or await pg.query_selector("body")
                text = await main.inner_text() if main else ""
                if "Did you mean" in text or re.search(r"\b\d+ (min|hr)\b", text):
                    break
            await asyncio.sleep(1)
            body = await pg.inner_text("body")
            return {"text": body, "url": pg.url}
        finally:
            await b.close()


def _clean_directions(text: str) -> str:
    stop = re.search(r"Explore nearby|New! Continue your trip|Sign in\s*\n", text)
    text = text[:stop.start()] if stop else text
    drop = {"options", "send directions to your phone", "copy link", "details", "preview", "leave now",
            "saved", "recents", "get app", "share", "layers", "directions"}
    lines = [ln.strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln and ln.lower() not in drop]
    # Skip the header (mode tabs, search boxes) up to the first real trip:
    # a duration followed by a distance (walk/drive/bike) or a time range (transit).
    dur = re.compile(r"^(\d+ hr( \d+ min)?|\d+ min|\d+h \d+m)$")
    nxt = re.compile(r"(\d(\.\d+)? (mile|miles|ft|km|m)$)|([AP]M\s*[\u2014\u2013-])")
    first = next((i for i in range(len(lines) - 1) if dur.match(lines[i]) and nxt.search(lines[i + 1])), None)
    if first is None:
        first = next((i for i, ln in enumerate(lines) if dur.match(ln)), 0)
    return "\n".join(lines[first:][:40])


def _osrm(origin: str, dest: str, mode: str) -> str:
    prof = {"walking": "foot", "bicycling": "bike", "driving": "car"}[mode]
    o, d = geocode(origin), geocode(dest)
    r = requests.get(f"https://routing.openstreetmap.de/routed-{prof}/route/v1/{prof}/"
                     f"{o[2]},{o[1]};{d[2]},{d[1]}", params={"overview": "false"}, timeout=20,
                     headers={"User-Agent": UA})
    js = r.json()
    if js.get("code") != "Ok":
        raise RuntimeError(js.get("message") or js.get("code"))
    rt = js["routes"][0]
    return (f"{round(rt['duration'] / 60)} min, {rt['distance'] / 1609.34:.1f} mi by {mode} "
            f"(from {o[0]} to {d[0]})")


def directions(origin: str = "", destination: str = "", mode: str = "walking") -> str:
    now = _now()
    mode = MODES.get(str(mode or "walking").strip().lower(), "walking")
    if not str(destination or "").strip():
        raise ValueError("need a destination")
    o, d = _anchor(origin), _anchor(destination)
    head = f"LIVE Google Maps {mode} directions, {o} -> {d}, fetched {stamp(now)} (leaving now)."
    err = ""
    try:
        res = _run(_gm_directions(o, d, mode))
        text = res["text"]
        if "Did you mean" in text:
            cands = _clean_directions(text.split("Did you mean", 1)[1])
            return (head + "\nGoogle Maps couldn't pin down a place. Did you mean one of these? "
                    "Call again with the exact address:\n" + cands[:800])
        body = _clean_directions(text)
        if re.search(r"\b\d+ (min|hr)\b", body):
            body = re.sub(r"\n{3,}", "\n\n", body)
            note = (" Bare numbers under a trip are city bus route numbers; 'N min late' is live bus tracking."
                    if mode == "transit" else "")
            return head + note + "\nRoute options (first is Google's pick):\n" + body[:1500]
        err = "no route found on the page"
    except Exception as e:
        err = str(e).split("\n")[0][:160]
    if mode == "transit":
        raise RuntimeError(f"Google Maps transit lookup failed ({err}); no free fallback for bus times")
    return (f"LIVE OpenStreetMap routing (OSRM), fetched {stamp(now)} — Google Maps failed ({err}):\n"
            + _osrm(o, d, mode))
