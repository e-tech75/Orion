#!/usr/bin/env python3
"""
Orion brann og varmepunkter: satellittdeteksjoner fra NASA FIRMS (VIIRS) → fires.json.

Krever gratis MAP_KEY i miljøvariabelen FIRMS_API_KEY.
API: https://firms.modaps.eosdis.nasa.gov/api/area/csv/{KEY}/{KILDE}/{OMRÅDE}/{DAGER}

Globalt hentes bare sikre deteksjoner (nominal/high), i Nord-Europa alle. Dataene oppdateres
etter hver satellittpassering, så vi henter høyst hver --max-age-min (standard 60) minutt.
Feiler kilden, gjenbrukes forrige fil.

Format (kompakt for mobil):
  {"generated", "source", "count", "fields": [...],
   "fires": [[lat, lon, frp_mw, conf, age_h, daynight, sat], ...], "errors"}
  conf: 0 = lav, 1 = nominell, 2 = høy. daynight: "D"/"N". sat: "N20", "NPP", "N21".

Bare standardbiblioteket. Bruk:
  python3 fires.py --out fires.json [--previous forrige.json] [--max-age-min 60]
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import sys
import time
import urllib.request

USER_AGENT = "Orion/1.0 (+https://github.com/e-tech75/orion)"
API = "https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/{src}/{area}/{days}"
SOURCES = [("VIIRS_NOAA20_NRT", "N20"), ("VIIRS_SNPP_NRT", "NPP"), ("VIIRS_NOAA21_NRT", "N21")]
FIELDS = ["lat", "lon", "frp", "conf", "age_h", "dn", "sat"]
NORDIC = (-30.0, 50.0, 45.0, 85.0)  # vest, sør, øst, nord
MAX_FIRES = 15000
NOW = dt.datetime.now(dt.timezone.utc)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch_csv(key: str, src: str, area: str, days: int = 1) -> list[dict]:
    url = API.format(key=key, src=src, area=area, days=days)
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=120) as r:
                text = r.read().decode("utf-8", "replace")
            if not text.lower().startswith("latitude"):
                raise RuntimeError(text.strip()[:200] or "tomt svar")
            return list(csv.DictReader(io.StringIO(text)))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"{src} {area}: {last}")


def num(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def age_hours(date: str, hhmm: str) -> float | None:
    try:
        t = dt.datetime.strptime(f"{date} {int(hhmm):04d}", "%Y-%m-%d %H%M").replace(tzinfo=dt.timezone.utc)
        return round((NOW - t).total_seconds() / 3600, 1)
    except (ValueError, TypeError):
        return None


def in_nordic(lat: float, lon: float) -> bool:
    w, s, e, n = NORDIC
    return s <= lat <= n and w <= lon <= e


def build(key: str) -> dict:
    errors: list[str] = []
    rows: list[list] = []
    seen: set[tuple] = set()
    used = []
    for src, short in SOURCES:
        try:
            data = fetch_csv(key, src, "world", 2)  # 1 = bare inneværende UTC-døgn; 2 dekker siste 24 t
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
            continue
        used.append(short)
        for r in data:
            lat, lon = num(r.get("latitude")), num(r.get("longitude"))
            if lat is None or lon is None:
                continue
            c = {"l": 0, "n": 1, "h": 2}.get((r.get("confidence") or "").strip().lower()[:1], 1)
            if c == 0 and not in_nordic(lat, lon):
                continue
            age = age_hours(r.get("acq_date", ""), r.get("acq_time", "0"))
            if age is not None and age > 24:
                continue
            # Samme punkt sett av flere satellitter: behold én
            k = (round(lat, 2), round(lon, 2))
            if k in seen:
                continue
            seen.add(k)
            frp = num(r.get("frp"))
            rows.append([round(lat, 4), round(lon, 4), round(frp, 1) if frp is not None else None, c,
                         age,
                         (r.get("daynight") or "").strip()[:1], short])
        log(f"{src}: {len(data)} rader")
    if len(rows) > MAX_FIRES:
        nordic = [x for x in rows if in_nordic(x[0], x[1])]
        rest = sorted((x for x in rows if not in_nordic(x[0], x[1])), key=lambda x: -(x[2] or 0))
        rows = nordic + rest[: max(0, MAX_FIRES - len(nordic))]
    return {
        "generated": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "NASA FIRMS VIIRS " + "/".join(used),
        "count": len(rows),
        "nordic": sum(1 for x in rows if in_nordic(x[0], x[1])),
        "fields": FIELDS,
        "fires": rows,
        "errors": errors,
    }


def load(path: str | None) -> dict | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d.get("fires"), list) else None
    except (OSError, ValueError, AttributeError):
        return None


def age_min(d: dict) -> float:
    try:
        g = dt.datetime.strptime(d["generated"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return (NOW - g).total_seconds() / 60
    except (KeyError, ValueError):
        return 1e9


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous")
    ap.add_argument("--max-age-min", type=float, default=60.0)
    a = ap.parse_args()

    key = os.environ.get("FIRMS_API_KEY", "").strip()
    prev = load(a.previous)
    if prev and age_min(prev) < a.max_age_min:
        log(f"Branndata er {age_min(prev):.0f} min gamle – gjenbrukes")
        result = prev
    elif not key:
        log("FIRMS_API_KEY mangler")
        result = prev or {"generated": None, "source": None, "count": 0, "fields": FIELDS, "fires": [],
                          "errors": ["FIRMS_API_KEY mangler"]}
    else:
        result = build(key)
        if not result["fires"] and prev:
            prev["errors"] = result["errors"]
            result = prev
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    log("Brann:", result.get("count"), "punkter,", result.get("nordic"), "i Nord-Europa, kilde:",
        result.get("source"), "feil:", result.get("errors"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
