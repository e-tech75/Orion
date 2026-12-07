#!/usr/bin/env python3
"""
Orion sweep: henter åpne datakilder, normaliserer og skriver snapshot.json.

Kjøres av GitHub Actions i det offentlige release-repoet (e-tech75/orion) hvert 15. minutt.
Bare standardbiblioteket. Hver kilde er isolert: feiler én, fortsetter resten.

Bruk:  python3 sweep.py --out snapshot.json [--previous forrige.json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import email.utils
import gzip
import json
import math
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

SCHEMA_VERSION = 1
USER_AGENT = "Orion/1.0 (+https://github.com/e-tech75/orion)"
TIMEOUT = 25

NOW = dt.datetime.now(dt.timezone.utc)


# ---------------------------------------------------------------- hjelpere

def iso(t: dt.datetime | None) -> str | None:
    if t is None:
        return None
    return t.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_time(value) -> dt.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        # millisekunder hvis stort tall
        sec = value / 1000 if value > 1e11 else value
        return dt.datetime.fromtimestamp(sec, dt.timezone.utc)
    s = str(value).strip()
    try:
        return email.utils.parsedate_to_datetime(s).astimezone(dt.timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    s2 = s.replace("Z", "+00:00")
    if re.match(r"^\d{4}-\d{2}-\d{2} \d", s2):
        s2 = s2.replace(" ", "T", 1)
    try:
        t = dt.datetime.fromisoformat(s2)
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def fetch(url: str, accept: str = "application/json") -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        return data


def fetch_json(url: str):
    return json.loads(fetch(url).decode("utf-8"))


def fetch_xml(url: str) -> ET.Element:
    return ET.fromstring(fetch(url, accept="application/rss+xml, application/xml, text/xml"))


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def centroid(geometry) -> tuple[float, float] | None:
    """Grov midtpunkt (lat, lon) for GeoJSON Point/Polygon/MultiPolygon."""
    if not geometry:
        return None
    gtype, coords = geometry.get("type"), geometry.get("coordinates")
    if gtype == "Point" and coords:
        return coords[1], coords[0]
    pts: list = []

    def walk(c):
        if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
            pts.append(c)
        elif isinstance(c, (list, tuple)):
            for x in c:
                walk(x)

    walk(coords)
    if not pts:
        return None
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)


# Grovt omriss av fastlands-Norge (lon, lat), tilstrekkelig for regionsortering.
NORWAY = [
    (4.5, 58.0), (7.0, 57.9), (8.3, 58.1), (10.6, 58.9), (11.4, 59.0), (11.8, 59.9),
    (12.6, 60.9), (12.2, 61.8), (12.9, 64.0), (14.0, 65.0), (16.0, 67.5), (18.0, 68.5),
    (20.0, 69.0), (21.5, 69.3), (23.0, 68.6), (25.0, 68.9), (26.5, 69.9), (28.5, 69.0),
    (31.2, 70.2), (28.5, 71.2), (25.5, 71.3), (19.0, 70.4), (15.0, 68.9), (12.0, 67.0),
    (9.5, 64.0), (6.5, 62.9), (4.6, 61.5), (4.6, 59.5),
]


def in_polygon(lon: float, lat: float, poly) -> bool:
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi + 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def region_of(lat: float | None, lon: float | None, hint: str | None = None) -> str:
    """norge | nordsjoen | norden | europa | global"""
    if hint:
        return hint
    if lat is None or lon is None:
        return "global"
    if in_polygon(lon, lat, NORWAY) or (76 <= lat <= 81 and 10 <= lon <= 34):  # inkl. Svalbard
        return "norge"
    if 51 <= lat <= 62 and -4 <= lon <= 9:
        return "nordsjoen"
    if 62 <= lat <= 75 and 0 <= lon <= 12:      # Norskehavet
        return "norge"
    if 69 <= lat <= 76 and 12 <= lon <= 40:     # Barentshavet
        return "norge"
    if 54 <= lat <= 72 and -25 <= lon <= 32:
        return "norden"
    if 35 <= lat <= 72 and -25 <= lon <= 45:
        return "europa"
    return "global"


REGION_BONUS = {"norge": 6, "nordsjoen": 5, "norden": 4, "europa": 2, "global": 0}


def event(**kw) -> dict:
    lat, lon = kw.get("lat"), kw.get("lon")
    kw["region"] = region_of(lat, lon, kw.get("region"))
    kw["lat"] = round(lat, 3) if lat is not None else None
    kw["lon"] = round(lon, 3) if lon is not None else None
    t = kw.get("time")
    kw["time"] = iso(t) if isinstance(t, dt.datetime) else t
    kw.setdefault("summary", "")
    kw.setdefault("url", None)
    return kw


# ---------------------------------------------------------------- kilder

def src_usgs() -> dict:
    data = fetch_json("https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson")
    events = []
    for f in data.get("features", []):
        p, g = f.get("properties", {}), f.get("geometry", {})
        lon, lat = g["coordinates"][0], g["coordinates"][1]
        mag = p.get("mag") or 0
        events.append(event(
            id=f"usgs:{f.get('id')}", kind="quake", source="USGS",
            title=f"Jordskjelv M{mag:.1f}", summary=p.get("place") or "",
            magnitude=mag, lat=lat, lon=lon, time=parse_time(p.get("time")),
            url=p.get("url"),
        ))
    return {"events": events}


def src_emsc() -> dict:
    start = (NOW - dt.timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%S")
    url = ("https://www.seismicportal.eu/fdsnws/event/1/query?format=json&limit=300"
           f"&minlat=48&maxlat=85&minlon=-35&maxlon=50&minmag=1.5&start={start}")
    data = fetch_json(url)
    events = []
    for f in data.get("features", []):
        p, g = f.get("properties", {}), f.get("geometry", {})
        lon, lat = g["coordinates"][0], g["coordinates"][1]
        mag = p.get("mag") or 0
        events.append(event(
            id=f"emsc:{f.get('id') or p.get('unid')}", kind="quake", source="EMSC",
            title=f"Jordskjelv M{mag:.1f}", summary=(p.get("flynn_region") or "").title(),
            magnitude=mag, lat=lat, lon=lon, time=parse_time(p.get("time")),
            url=f"https://www.seismicportal.eu/eventdetails.html?unid={p.get('unid')}" if p.get("unid") else None,
        ))
    return {"events": events}


MET_LEVEL = {"yellow": 1, "orange": 2, "red": 3}


def src_met_alerts() -> dict:
    data = fetch_json("https://api.met.no/weatherapi/metalerts/2.0/current.json?lang=no")
    groups: dict = {}
    for f in data.get("features", []):
        p = f.get("properties", {})
        level_raw = str(p.get("awareness_level") or "")
        color = next((c for c in MET_LEVEL if c in level_raw.lower()), None)
        if not color:
            continue
        name = p.get("eventAwarenessName") or p.get("title") or "Farevarsel"
        c = centroid(f.get("geometry"))
        g = groups.setdefault((name, color), {"areas": [], "points": [], "ids": [],
                                              "until": None, "desc": p.get("description") or ""})
        area = p.get("area") or ""
        g["areas"].append(area)
        g["ids"].append(str(p.get("id") or area))
        if c:
            g["points"].append([round(c[0], 3), round(c[1], 3), area])
        until = p.get("eventEndingTime")
        if until and (g["until"] is None or until > g["until"]):
            g["until"] = until
    events = []
    for (name, color), g in groups.items():
        n = len(g["areas"])
        lats = [pt[0] for pt in g["points"]]
        lons = [pt[1] for pt in g["points"]]
        lat = sum(lats) / len(lats) if lats else None
        lon = sum(lons) / len(lons) if lons else None
        summary = ", ".join(g["areas"][:4]) + (f" og {n - 4} til" if n > 4 else "")
        events.append(event(
            id=f"met:{name}:{color}", kind="warning", source="MET Norge",
            title=f"{name}" + (f" ({n} områder)" if n > 1 else ""),
            summary=summary, detail=g["desc"][:600], level=color,
            lat=lat, lon=lon, region="norge", points=g["points"][:40],
            time=NOW, until=g["until"], url="https://www.yr.no/nb/farevarsler",
            severity_hint=MET_LEVEL[color],
        ))
    return {"events": events}


METEOALARM_COUNTRIES = {
    "sweden": ("Sverige", 62.0, 15.5, "norden"), "denmark": ("Danmark", 56.0, 10.0, "norden"),
    "finland": ("Finland", 63.0, 26.0, "norden"), "iceland": ("Island", 64.9, -18.5, "norden"),
    "united-kingdom": ("Storbritannia", 54.5, -2.5, "europa"), "netherlands": ("Nederland", 52.2, 5.5, "europa"),
    "germany": ("Tyskland", 51.0, 10.0, "europa"),
}
METEOALARM_SEVERITY = {"moderate": 1, "severe": 2, "extreme": 3}


def src_meteoalarm() -> dict:
    events, errors = [], []
    for slug, (name, lat, lon, reg) in METEOALARM_COUNTRIES.items():
        try:
            data = fetch_json(f"https://feeds.meteoalarm.org/api/v1/warnings/feeds-{slug}")
        except Exception as e:  # én nasjon kan feile uten å stoppe resten
            errors.append(f"{slug}: {e}")
            continue
        seen = set()
        for w in data.get("warnings", []):
            alert = w.get("alert", {})
            infos = alert.get("info", [])
            info = next((i for i in infos if str(i.get("language", "")).lower().startswith("en")), infos[0] if infos else None)
            if not info:
                continue
            sev = METEOALARM_SEVERITY.get(str(info.get("severity", "")).lower())
            if not sev:
                continue
            areas = ", ".join(a.get("areaDesc", "") for a in info.get("area", [])[:3])
            key = (info.get("event"), sev)
            if key in seen:      # én hendelse per type og nivå per land
                continue
            seen.add(key)
            expires = parse_time(info.get("expires"))
            if expires and expires < NOW:
                continue
            events.append(event(
                id=f"meteoalarm:{slug}:{info.get('event')}:{sev}", kind="warning", source="MeteoAlarm",
                title=f"{name}: {info.get('event') or 'Farevarsel'}", summary=areas,
                level={1: "yellow", 2: "orange", 3: "red"}[sev],
                lat=lat, lon=lon, region=reg, time=parse_time(info.get("onset") or alert.get("sent")) or NOW,
                until=iso(expires), url="https://meteoalarm.org", severity_hint=sev,
            ))
    if errors and not events:
        raise RuntimeError("; ".join(errors))
    return {"events": events, "warnings": errors}


def src_nve_avalanche() -> dict:
    day = NOW.strftime("%Y-%m-%d")
    data = fetch_json(f"https://api01.nve.no/hydrology/forecast/avalanche/v6.3.0/api/RegionSummary/Simple/1/{day}/{day}")
    events = []
    for region in data:
        warnings = region.get("AvalancheWarningList") or []
        for w in warnings:
            try:
                level = int(w.get("DangerLevel") or 0)
            except ValueError:
                level = 0
            if level < 3:
                continue
            name = region.get("Name") or w.get("RegionName") or "Ukjent region"
            events.append(event(
                id=f"nve-skred:{region.get('Id')}:{w.get('ValidFrom', day)[:10]}", kind="avalanche",
                source="NVE Varsom", title=f"Snøskredfare {level}: {name}",
                summary=(w.get("MainText") or "").strip(), level=str(level),
                lat=None, lon=None, region="norge", time=parse_time(w.get("ValidFrom")) or NOW,
                url="https://varsom.no/snoskredvarsling/", severity_hint=min(3, level - 2),
            ))
    return {"events": events}


GDACS_LEVEL = {"green": 0, "orange": 2, "red": 3}
GDACS_KIND = {"EQ": "Jordskjelv", "TC": "Tropisk syklon", "FL": "Flom", "VO": "Vulkan",
              "DR": "Tørke", "WF": "Skogbrann", "TS": "Tsunami"}


def src_gdacs() -> dict:
    frm = (NOW - dt.timedelta(days=10)).strftime("%Y-%m-%d")
    to = NOW.strftime("%Y-%m-%d")
    urls = [
        "https://www.gdacs.org/gdacsapi/api/events/geteventlist/EVENTS4APP",
        f"https://www.gdacs.org/gdacsapi/api/events/geteventlist/SEARCH?fromdate={frm}&todate={to}"
        "&alertlevel=Green;Orange;Red&eventlist=TC;FL;VO;DR;WF",
        "https://www.gdacs.org/gdacsapi/api/events/geteventlist/MAP",
    ]
    data, errors = None, []
    for u in urls:
        try:
            data = fetch_json(u)
            break
        except Exception as e:
            errors.append(f"{u.split('/')[-1][:20]}: {e}")
    if data is None:
        raise RuntimeError("; ".join(errors))
    events = []
    for f in data.get("features", []):
        p = f.get("properties", {})
        level = GDACS_LEVEL.get(str(p.get("alertlevel", "")).lower(), 0)
        c = centroid(f.get("geometry"))
        lat, lon = c if c else (None, None)
        region = region_of(lat, lon)
        if level == 0 and region == "global":
            continue
        if p.get("eventtype") in ("EQ", "TC"):   # jordskjelv: USGS/EMSC, sykloner: src_cyclones
            continue
        to_date = parse_time(p.get("todate"))
        if to_date and to_date < NOW - dt.timedelta(days=3):
            continue
        kind_no = GDACS_KIND.get(p.get("eventtype"), p.get("eventtype") or "Hendelse")
        report = (p.get("url") or {}).get("report") if isinstance(p.get("url"), dict) else None
        events.append(event(
            id=f"gdacs:{p.get('eventtype')}{p.get('eventid')}", kind="disaster", source="GDACS",
            title=f"{kind_no}: {p.get('country') or p.get('name') or ''}".strip(": "),
            summary=p.get("description") or p.get("name") or "",
            level=str(p.get("alertlevel", "")).lower(), lat=lat, lon=lon,
            time=parse_time(p.get("fromdate")) or NOW, url=report, severity_hint=level,
        ))
    return {"events": events, "warnings": errors}


# Saffir–Simpson i km/t (vedvarende vind): (nedre grense, kategori, norsk navn)
TC_SCALE = [(252, 5, "kategori 5"), (209, 4, "kategori 4"), (178, 3, "kategori 3"), (154, 2, "kategori 2"),
            (119, 1, "kategori 1"), (63, 0, "tropisk storm"), (0, -1, "tropisk lavtrykk")]
TC_WORDS = [("super typhoon", "Supertyfon"), ("typhoon", "Tyfon"), ("hurricane", "Orkan"),
            ("severe tropical cyclone", "Kraftig syklon"), ("cyclone", "Syklon"),
            ("tropical storm", "Tropisk storm"), ("tropical depression", "Tropisk lavtrykk")]


def _tc_track(eventid, episodeid) -> list:
    """Banepunkter (observert og varslet) fra GDACS, [lat, lon, etikett], eldste først."""
    url = (f"https://www.gdacs.org/gdacsapi/api/polygons/getgeometry?eventtype=TC"
           f"&eventid={eventid}&episodeid={episodeid}")
    try:
        data = fetch_json(url)
    except Exception:
        return []
    # Banen ligger som linjestykker «Line_Line_<n>» i rekkefølge
    lines = []
    for f in data.get("features", []):
        g = f.get("geometry") or {}
        cls = str((f.get("properties") or {}).get("Class") or "")
        m = re.match(r"Line_Line_(\d+)$", cls)
        if g.get("type") == "LineString" and m:
            lines.append((int(m.group(1)), g.get("coordinates") or [], f.get("properties") or {}))
    lines.sort(key=lambda x: x[0])
    coords = []
    for _, cs, _p in lines:
        for c in cs:
            if not coords or coords[-1][:2] != c[:2]:
                coords.append(c)
    if len(coords) > 60:   # tynn ut, behold første og siste
        step = len(coords) / 59
        coords = [coords[int(i * step)] for i in range(59)] + [coords[-1]]
    return [[round(c[1], 2), round(c[0], 2), ""] for c in coords]


def src_cyclones() -> dict:
    """Tropiske sykloner globalt fra GDACS, med vindstyrke, kategori og bane."""
    data = fetch_json("https://www.gdacs.org/gdacsapi/api/events/geteventlist/EVENTS4APP")
    events, sample = [], None
    for f in data.get("features", []):
        p = f.get("properties", {})
        if p.get("eventtype") != "TC":
            continue
        sample = sample or {k: p.get(k) for k in ("name", "eventname", "severitydata", "alertlevel", "iscurrent")}
        to_date = parse_time(p.get("todate"))
        if to_date and to_date < NOW - dt.timedelta(days=2):
            continue
        sev = p.get("severitydata") or {}
        try:
            wind = float(sev.get("severity") or 0)
        except (TypeError, ValueError):
            wind = 0.0
        if str(sev.get("severityunit", "km/h")).lower().startswith("m/s"):
            wind *= 3.6
        cat, cat_name = next((c, n) for lim, c, n in TC_SCALE if wind >= lim)
        text = str(sev.get("severitytext") or p.get("name") or "")
        word = next((no for en, no in TC_WORDS if en in text.lower()), None) or \
            ("Orkan" if cat >= 1 else "Tropisk storm" if cat == 0 else "Tropisk lavtrykk")
        name = str(p.get("eventname") or p.get("name") or "").split("-")[0].strip().title()
        level = GDACS_LEVEL.get(str(p.get("alertlevel", "")).lower(), 0)
        severity = max(level, 3 if cat >= 3 else 2 if cat >= 1 else 1 if cat == 0 else 0)
        track = _tc_track(p.get("eventid"), p.get("episodeid"))
        c = centroid(f.get("geometry"))
        lat, lon = c if c else (None, None)
        report = (p.get("url") or {}).get("report") if isinstance(p.get("url"), dict) else None
        country = p.get("country") or ""
        events.append(event(
            id=f"tc:{p.get('eventid')}", kind="storm", source="GDACS",
            title=f"{word} {name}".strip(),
            summary=" · ".join(x for x in [
                cat_name.capitalize(),
                f"{wind:.0f} km/t ({wind / 3.6:.0f} m/s)" if wind else "",
                f"berører {country}" if country else "over havet",
            ] if x),
            level=str(p.get("alertlevel", "")).lower(), lat=lat, lon=lon,
            time=parse_time(p.get("fromdate")) or NOW, until=iso(to_date) if to_date else None,
            url=report, severity_hint=severity, points=track or None, magnitude=round(wind),
        ))
    warnings = [] if events or sample is None else []
    if sample:
        print("GDACS TC-eksempel:", json.dumps(sample, ensure_ascii=False)[:300], file=sys.stderr)
    return {"events": events, "warnings": warnings}


# NWS-varsler som tas med ved alvorlighet «Severe» (alt «Extreme» tas med)
NWS_SEVERE = {
    "Tornado Warning": "Tornadovarsel", "Hurricane Warning": "Orkanvarsel", "Typhoon Warning": "Tyfonvarsel",
    "Tropical Storm Warning": "Varsel om tropisk storm", "Storm Surge Warning": "Stormflo",
    "Extreme Wind Warning": "Ekstrem vind", "Hurricane Force Wind Warning": "Orkan på havet",
    "Blizzard Warning": "Snøstorm", "Ice Storm Warning": "Isstorm", "Extreme Cold Warning": "Ekstrem kulde",
    "Extreme Heat Warning": "Ekstrem hete", "Excessive Heat Warning": "Ekstrem hete",
    "Flash Flood Emergency": "Flomnødsituasjon", "Tsunami Warning": "Tsunamivarsel",
    "High Wind Warning": "Sterk vind", "Winter Storm Warning": "Vinterstorm",
}


def src_nws() -> dict:
    """Ekstremvarsler fra USAs værvarsling (NWS), gruppert per varseltype."""
    data = json.loads(fetch("https://api.weather.gov/alerts/active?status=actual&severity=Extreme,Severe",
                            accept="application/geo+json").decode("utf-8"))
    groups: dict = {}
    for f in data.get("features", []):
        p = f.get("properties", {})
        name = p.get("event") or ""
        sev = p.get("severity")
        if sev != "Extreme" and name not in NWS_SEVERE:
            continue
        g = groups.setdefault(name, {"areas": [], "points": [], "sev": 0, "onset": None, "ends": None,
                                     "extreme": False})
        area = (p.get("areaDesc") or "").split(";")[0].strip()
        g["areas"].append(area)
        g["extreme"] |= sev == "Extreme"
        c = centroid(f.get("geometry"))
        if c:
            g["points"].append([round(c[0], 2), round(c[1], 2), area[:40]])
        on = parse_time(p.get("onset") or p.get("effective"))
        end = parse_time(p.get("ends") or p.get("expires"))
        if on and (g["onset"] is None or on < g["onset"]):
            g["onset"] = on
        if end and (g["ends"] is None or end > g["ends"]):
            g["ends"] = end
    events = []
    for name, g in groups.items():
        if not g["points"]:
            continue   # varsler uten geometri (bare soner) kan ikke plasseres
        lat = sum(x[0] for x in g["points"]) / len(g["points"])
        lon = sum(x[1] for x in g["points"]) / len(g["points"])
        n = len(g["areas"])
        no = NWS_SEVERE.get(name, name)
        severity = 3 if name == "Tornado Warning" and g["extreme"] else 2 if g["extreme"] or "Tornado" in name \
            or "Hurricane" in name or "Typhoon" in name else 1
        uniq = list(dict.fromkeys(a for a in g["areas"] if a))
        events.append(event(
            id=f"nws:{name.lower().replace(' ', '-')}", kind="warning", source="NWS (USA)",
            title=f"USA: {no}" + (f" ({n} områder)" if n > 1 else ""),
            summary=", ".join(uniq[:4]) + (f" og {len(uniq) - 4} til" if len(uniq) > 4 else ""),
            lat=lat, lon=lon, time=g["onset"] or NOW, until=iso(g["ends"]) if g["ends"] else None,
            url="https://www.weather.gov/", severity_hint=severity, points=g["points"][:40],
        ))
    return {"events": events}


def src_space_weather() -> dict:
    data = fetch_json("https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json")
    rows = []
    if data and isinstance(data[0], list):        # eldre format: tabell med header
        header = data[0]
        rows = [dict(zip(header, r)) for r in data[1:]]
    else:
        rows = data
    series = []
    for r in rows:
        t = parse_time(r.get("time_tag"))
        try:
            kp = float(r.get("Kp") if "Kp" in r else r.get("kp_index"))
        except (TypeError, ValueError):
            continue
        if t:
            series.append((t, kp))
    series.sort()
    if not series:
        raise RuntimeError("ingen Kp-data")
    last_t, last_kp = series[-1]
    kp_24h = max(k for t, k in series if t >= NOW - dt.timedelta(hours=24)) if any(
        t >= NOW - dt.timedelta(hours=24) for t, _ in series) else last_kp
    events = []
    if last_kp >= 5:
        g = min(5, int(last_kp) - 4)
        events.append(event(
            id=f"swpc:storm:{last_t.strftime('%Y%m%d%H')}", kind="space", source="NOAA SWPC",
            title=f"Geomagnetisk storm G{g} (Kp {last_kp:.0f})",
            summary="Nordlys langt sør. Mulige forstyrrelser i GPS/GNSS, HF-radio og kraftnett i nord.",
            lat=69.6, lon=18.9, region="norge", time=last_t,
            url="https://www.swpc.noaa.gov/", severity_hint=1 if last_kp < 7 else (2 if last_kp < 8 else 3),
        ))
    aurora = "lav" if last_kp < 3 else ("moderat" if last_kp < 5 else ("høy" if last_kp < 7 else "svært høy"))
    return {
        "events": events,
        "space": {"kp": last_kp, "kpMax24h": kp_24h, "time": iso(last_t), "aurora": aurora,
                  "series": [{"t": iso(t), "kp": k} for t, k in series[-24:]]},
    }


MARKETS = [
    ("BZ=F", "Brent", "USD/fat"), ("CL=F", "WTI", "USD/fat"), ("TTF=F", "Gass TTF", "EUR/MWh"),
    ("EURNOK=X", "EUR/NOK", "NOK"), ("USDNOK=X", "USD/NOK", "NOK"), ("OSEBX.OL", "OSEBX", "poeng"),
    ("EQNR.OL", "Equinor", "NOK"), ("GC=F", "Gull", "USD/oz"), ("^GSPC", "S&P 500", "poeng"),
]


def src_markets() -> dict:
    out, errors = [], []
    for sym, name, unit in MARKETS:
        try:
            q = urllib.parse.quote(sym)
            data = fetch_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?range=5d&interval=1d")
            meta = data["chart"]["result"][0]["meta"]
            price = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            closes = [c for c in (data["chart"]["result"][0].get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c]
            if len(closes) >= 2:
                prev = closes[-2]
            change = ((price - prev) / prev * 100) if price and prev else None
            out.append({"symbol": sym, "name": name, "unit": unit, "price": price,
                        "changePct": round(change, 2) if change is not None else None,
                        "time": iso(parse_time(meta.get("regularMarketTime")))})
        except Exception as e:
            errors.append(f"{sym}: {e}")
        time.sleep(0.3)
    if not out:
        raise RuntimeError("; ".join(errors) or "ingen markedsdata")
    events = []
    for m in out:
        if m["changePct"] is not None and m["symbol"] in ("BZ=F", "TTF=F", "EURNOK=X", "OSEBX.OL") \
                and abs(m["changePct"]) >= (2 if m["symbol"] == "EURNOK=X" else 4):
            arrow = "opp" if m["changePct"] > 0 else "ned"
            events.append(event(
                id=f"marked:{m['symbol']}:{NOW.strftime('%Y%m%d')}", kind="market", source="Marked",
                title=f"{m['name']} {arrow} {abs(m['changePct']):.1f} %",
                summary=f"Siste: {m['price']:.2f} {m['unit']}", lat=None, lon=None,
                region="norge", time=NOW, severity_hint=1,
            ))
    return {"markets": out, "events": events, "warnings": errors}


POWER_AREAS = {"NO1": "Øst", "NO2": "Sør", "NO3": "Midt", "NO4": "Nord", "NO5": "Vest"}


def src_power() -> dict:
    oslo = NOW.astimezone(dt.timezone(dt.timedelta(hours=1)))  # norsk vintertid holder for dato
    out = []
    for area, name in POWER_AREAS.items():
        url = f"https://www.hvakosterstrommen.no/api/v1/prices/{oslo:%Y}/{oslo:%m-%d}_{area}.json"
        rows = fetch_json(url)
        prices = [(parse_time(r["time_start"]), parse_time(r["time_end"]), r["NOK_per_kWh"]) for r in rows]
        now_price = next((p for s, e, p in prices if s and e and s <= NOW < e), None)
        values = [p for _, _, p in prices]
        out.append({"area": area, "name": name, "now": now_price,
                    "avg": round(sum(values) / len(values), 4) if values else None,
                    "min": min(values) if values else None, "max": max(values) if values else None})
    return {"power": out}


NEWS_FEEDS = [
    ("NRK", "https://www.nrk.no/toppsaker.rss", "norge"),
    ("NRK Urix", "https://www.nrk.no/urix/toppsaker.rss", "global"),
    ("E24", "https://e24.no/rss2/", "norge"),
    ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml", "global"),
    ("CNN", "http://rss.cnn.com/rss/edition_world.rss", "global"),
    ("CNN", "http://rss.cnn.com/rss/edition.rss", "global"),
]


def src_news() -> dict:
    items, errors, seen = [], [], set()
    for name, url, region in NEWS_FEEDS:
        try:
            root = fetch_xml(url)
        except Exception as e:
            errors.append(f"{name}: {e}")
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            if not title:
                continue
            # Samme sak kan stå flere ganger i en strøm og i flere strømmer (NRK/Urix)
            key = link or title
            if key in seen:
                continue
            seen.add(key)
            items.append({"source": name, "region": region, "title": title, "url": link,
                          "time": iso(parse_time(it.findtext("pubDate")))})
            if sum(1 for x in items if x["source"] == name) >= 12:
                break
    if not items:
        raise RuntimeError("; ".join(errors) or "ingen nyheter")
    items.sort(key=lambda x: x["time"] or "", reverse=True)
    return {"news": items, "warnings": errors}


def balance_news(items: list[dict], total: int = 48) -> list[dict]:
    """Jevn fordeling: hver kilde får plass (CNN mangler ofte ferske tidsstempler og havnet ellers bakerst)."""
    by_src: dict[str, list[dict]] = {}
    for it in items:
        by_src.setdefault(it["source"], []).append(it)
    per = max(4, total // max(1, len(by_src)))
    picked = [it for lst in by_src.values() for it in lst[:per]]
    picked.sort(key=lambda x: x.get("time") or "", reverse=True)
    return picked[:total]


SOURCES = {
    "usgs": src_usgs, "emsc": src_emsc, "met": src_met_alerts, "meteoalarm": src_meteoalarm,
    "nve_skred": src_nve_avalanche, "gdacs": src_gdacs, "sykloner": src_cyclones, "nws": src_nws, "romvaer": src_space_weather,
    "marked": src_markets, "strom": src_power, "nyheter": src_news,
}


# ---------------------------------------------------------------- vurdering

def quake_severity(mag: float, region: str) -> int:
    if region in ("norge", "nordsjoen", "norden"):
        return 3 if mag >= 5 else 2 if mag >= 4 else 1 if mag >= 3 else 0
    if region == "europa":
        return 3 if mag >= 6.5 else 2 if mag >= 5.5 else 1 if mag >= 4.5 else 0
    return 3 if mag >= 7.5 else 2 if mag >= 6.5 else 1 if mag >= 5.5 else 0


def merge_quakes(events: list[dict]) -> list[dict]:
    """Slår sammen samme skjelv fra USGS og EMSC (±90 s, < 100 km). EMSC foretrekkes i Europa."""
    quakes = sorted([e for e in events if e["kind"] == "quake"], key=lambda e: e["source"] != "EMSC")
    kept: list[dict] = []
    for q in quakes:
        tq = parse_time(q["time"])
        dup = False
        for k in kept:
            tk = parse_time(k["time"])
            if tq and tk and abs((tq - tk).total_seconds()) <= 90 and \
                    haversine_km(q["lat"], q["lon"], k["lat"], k["lon"]) < 100:
                dup = True
                break
        if not dup:
            kept.append(q)
    return [e for e in events if e["kind"] != "quake"] + kept


def score(e: dict) -> float:
    t = parse_time(e.get("time")) or NOW
    age_h = max(0.0, (NOW - t).total_seconds() / 3600)
    recency = max(0.0, 4 - age_h / 6)    # 4 poeng nå, 0 etter 24 t
    return e["severity"] * 10 + REGION_BONUS[e["region"]] + recency


def assess(events: list[dict]) -> list[dict]:
    out = []
    for e in merge_quakes(events):
        if e["kind"] == "quake":
            e["severity"] = quake_severity(e.get("magnitude") or 0, e["region"])
            # små skjelv langt unna er støy
            if e["severity"] == 0 and e["region"] not in ("norge", "nordsjoen"):
                continue
        else:
            e["severity"] = int(e.pop("severity_hint", 1) or 0)
        e.pop("severity_hint", None)
        e["score"] = round(score(e), 2)
        out.append(e)
    out.sort(key=lambda e: e["score"], reverse=True)
    return out


def apply_delta(events: list[dict], previous: dict | None) -> dict:
    prev_events = {e["id"]: e for e in (previous or {}).get("events", [])}
    new_ids, escalated = [], []
    for e in events:
        p = prev_events.get(e["id"])
        if p is None:
            e["firstSeen"] = iso(NOW)
            if previous:
                new_ids.append(e["id"])
        else:
            e["firstSeen"] = p.get("firstSeen") or p.get("time")
            if e["severity"] > p.get("severity", 0):
                escalated.append(e["id"])
    current = {e["id"] for e in events}
    return {
        "since": (previous or {}).get("generated"),
        "new": new_ids,
        "escalated": escalated,
        "resolved": len([i for i in prev_events if i not in current]),
    }


# ---------------------------------------------------------------- hovedløp

def run_source(name, fn):
    start = time.monotonic()
    try:
        res = fn()
        return name, res, {"ok": True, "ms": int((time.monotonic() - start) * 1000),
                           "count": len(res.get("events", [])) + len(res.get("markets", []))
                           + len(res.get("power", [])) + len(res.get("news", [])),
                           "warnings": res.get("warnings") or []}
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        return name, {}, {"ok": False, "ms": int((time.monotonic() - start) * 1000),
                          "error": f"{type(e).__name__}: {e}"[:300]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous")
    ap.add_argument("--only", help="kommaseparerte kilder (for testing)")
    args = ap.parse_args()

    previous = None
    if args.previous:
        try:
            with open(args.previous, encoding="utf-8") as f:
                previous = json.load(f)
        except (OSError, ValueError):
            previous = None

    selected = {k: v for k, v in SOURCES.items() if not args.only or k in args.only.split(",")}
    results, status = {}, {}
    with cf.ThreadPoolExecutor(max_workers=len(selected)) as pool:
        for name, res, st in pool.map(lambda kv: run_source(*kv), selected.items()):
            results[name], status[name] = res, st

    events = [e for r in results.values() for e in r.get("events", [])]
    events = assess(events)
    delta = apply_delta(events, previous)

    # Faller en kilde ut, behold forrige data for den (siste kjente gode)
    def keep(key, src):
        if status.get(src, {}).get("ok"):
            return results[src].get(key)
        return (previous or {}).get(key)

    snapshot = {
        "schema": SCHEMA_VERSION,
        "generated": iso(NOW),
        "events": events[:250],
        "delta": delta,
        "markets": keep("markets", "marked") or [],
        "power": keep("power", "strom") or [],
        "space": keep("space", "romvaer"),
        "news": balance_news(keep("news", "nyheter") or []),
        "sources": status,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))

    ok = sum(1 for s in status.values() if s["ok"])
    print(f"Sweep {iso(NOW)}: {ok}/{len(status)} kilder OK, {len(events)} hendelser, "
          f"{len(delta['new'])} nye, {len(delta['escalated'])} eskalert")
    for name, s in status.items():
        print(f"  {'OK ' if s['ok'] else 'FEIL'} {name:12} {s['ms']:>6} ms  "
              f"{s.get('count', '')} {s.get('error', '')} {'; '.join(s.get('warnings', []))[:200]}")
    for e in events[:10]:
        print(f"  [{e['severity']}] {e['region']:9} {e['title']} – {e['summary'][:60]}")
    return 0 if ok > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
