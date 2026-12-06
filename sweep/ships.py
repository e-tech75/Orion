#!/usr/bin/env python3
"""
Orion skipstrafikk: siste AIS-posisjon per fartøy i norske og nærliggende farvann → ships.json.

Kilder, i prioritert rekkefølge:
  1. BarentsWatch AIS (Kystverket) – krever gratis klient: BARENTSWATCH_CLIENT_ID / _SECRET.
  2. Kystverkets åpne AIS-strøm (NMEA over TCP, NLOD) – ingen nøkkel. Lytter en stund og dekoder selv.
     Navn og skipstype kommer sjeldnere enn posisjoner, så de mellomlagres i ships_static.json
     mellom kjøringene.
Faller begge ut, gjenbrukes forrige ships.json (siste kjente gode).

Format (kompakt for mobil):
  {"generated", "source", "count", "fields": [...], "ships": [[mmsi, lat, lon, sog, cog, hdg, type,
   name, dest, len, navstat, age_min], ...]}

Bare standardbiblioteket. Bruk:
  python3 ships.py --out ships.json [--previous forrige.json] [--static ships_static.json] [--listen 75]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import socket
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "Orion/1.0 (+https://github.com/e-tech75/orion)"
TOKEN_URL = "https://id.barentswatch.no/connect/token"
LATEST_URL = "https://live.ais.barentswatch.no/v1/latest/combined"
KYSTVERKET = ("153.44.253.27", 5631)
FIELDS = ["mmsi", "lat", "lon", "sog", "cog", "hdg", "type", "name", "dest", "len", "navstat", "age_min"]

# Område: Nordsjøen, norskekysten, Norskehavet, Barentshavet, Skagerrak/Kattegat
LAT_MIN, LAT_MAX, LON_MIN, LON_MAX = 51.0, 82.0, -12.0, 45.0
MAX_AGE_MIN = 120
MAX_SHIPS = 13000

# Digitraffic (Fintraffic, CC BY 4.0): Østersjøen, Bottenviken og Finskebukta
DIGITRAFFIC_LOCATIONS = "https://meri.digitraffic.fi/api/ais/v1/locations"
DIGITRAFFIC_VESSELS = "https://meri.digitraffic.fi/api/ais/v1/vessels"
BALTIC = (53.0, 67.0, 9.0, 32.0)  # lat min/maks, lon min/maks
STATIC_KEEP_DAYS = 10

NOW = dt.datetime.now(dt.timezone.utc)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def num(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def parse_time(s) -> dt.datetime | None:
    if not isinstance(s, str) or not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    # Kutt brøkdeler til mikrosekunder (BarentsWatch kan gi 7 desimaler)
    if "." in s:
        head, rest = s.split(".", 1)
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        s = f"{head}.{frac[:6]}{tz}"
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def in_area(lat, lon) -> bool:
    return lat is not None and lon is not None and LAT_MIN <= lat <= LAT_MAX and LON_MIN <= lon <= LON_MAX


def clean(s) -> str:
    return " ".join(str(s or "").replace("@", " ").split())[:32]


def record(mmsi, lat, lon, sog, cog, hdg, typ, name, dest, length, navstat, age_min):
    return [
        int(mmsi), round(lat, 4), round(lon, 4),
        None if sog is None else round(sog, 1),
        None if cog is None else int(round(cog)) % 360,
        None if hdg is None else int(hdg),
        None if typ is None else int(typ),
        clean(name), clean(dest),
        None if not length else int(length),
        None if navstat is None else int(navstat),
        max(0, int(age_min)),
    ]


# ---------------------------------------------------------------- BarentsWatch

def http(url, data=None, headers=None, timeout=60):
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def pick(row: dict, *keys):
    for k in keys:
        if k in row and row[k] is not None:
            return row[k]
    return None


def _gunzip_json(raw: bytes):
    import gzip
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def from_digitraffic() -> list[list]:
    """Siste posisjon for fartøy i Østersjøen fra Digitraffic (ingen nøkkel)."""
    headers = {"Digitraffic-User": "Orion/github.com-e-tech75-orion", "Accept-Encoding": "gzip"}
    locs = _gunzip_json(http(DIGITRAFFIC_LOCATIONS, headers=headers, timeout=90))
    meta: dict[int, dict] = {}
    try:
        for v in _gunzip_json(http(DIGITRAFFIC_VESSELS, headers=headers, timeout=90)):
            if isinstance(v, dict) and v.get("mmsi"):
                meta[int(v["mmsi"])] = v
    except Exception as e:  # noqa: BLE001
        log(f"Digitraffic-fartøysdata feilet: {e}")
    la0, la1, lo0, lo1 = BALTIC
    out = []
    now_ms = NOW.timestamp() * 1000
    for f in locs.get("features", []):
        p = f.get("properties") or {}
        c = (f.get("geometry") or {}).get("coordinates") or []
        if len(c) < 2:
            continue
        lon, lat = num(c[0]), num(c[1])
        mmsi = p.get("mmsi") or f.get("mmsi")
        if lat is None or lon is None or not mmsi or not (la0 <= lat <= la1 and lo0 <= lon <= lo1):
            continue
        ts = num(p.get("timestampExternal"))
        age = (now_ms - ts) / 60000 if ts else 0
        if age > MAX_AGE_MIN:
            continue
        m = meta.get(int(mmsi), {})
        a, b = num(m.get("referencePointA")), num(m.get("referencePointB"))
        length = (a or 0) + (b or 0) if a is not None or b is not None else None
        sog, cog, hdg = num(p.get("sog")), num(p.get("cog")), num(p.get("heading"))
        out.append(record(
            mmsi, lat, lon,
            None if sog is None or sog >= 102.3 else sog,
            None if cog is None or cog >= 360 else cog,
            None if hdg is None or hdg >= 360 else hdg,
            m.get("shipType"), m.get("name"), m.get("destination"),
            length if length and length < 500 else None,
            p.get("navStat"), age,
        ))
    return out


def from_barentswatch(cid: str, secret: str) -> list[list]:
    body = urllib.parse.urlencode({
        "client_id": cid, "client_secret": secret, "scope": "ais", "grant_type": "client_credentials",
    }).encode()
    try:
        tok = json.loads(http(TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"}, 30))
    except urllib.error.HTTPError as e:
        # OAuth-feilen («invalid_client», «invalid_scope» …) inneholder ingen hemmeligheter
        detail = e.read().decode("utf-8", "ignore")[:200]
        hint = "" if ":" in cid else " (klient-ID skal være på formen e-post:klientnavn)"
        raise RuntimeError(f"token HTTP {e.code}: {detail}{hint}") from None
    token = tok["access_token"]
    auth = {"Authorization": f"Bearer {token}"}
    try:
        # Full modell gir også lengde og destinasjon; faller tilbake til standard om den avvises
        rows = json.loads(http(LATEST_URL + "?modelType=Full&modelFormat=Json", headers=auth, timeout=90))
    except urllib.error.HTTPError as e:
        log(f"BarentsWatch Full-modell avvist ({e.code}), prøver standard")
        try:
            rows = json.loads(http(LATEST_URL, headers=auth, timeout=90))
        except urllib.error.HTTPError as e2:
            raise RuntimeError(f"posisjoner HTTP {e2.code}: {e2.read().decode('utf-8', 'ignore')[:200]}") from None
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        log("BarentsWatch-felter:", ", ".join(sorted(rows[0].keys())))
    if isinstance(rows, dict):  # GeoJSON-variant e.l.
        rows = rows.get("features") or rows.get("data") or []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if "properties" in row and isinstance(row["properties"], dict):
            props = dict(row["properties"])
            coords = (row.get("geometry") or {}).get("coordinates") or [None, None]
            props.setdefault("longitude", coords[0])
            props.setdefault("latitude", coords[1])
            row = props
        lat, lon = num(pick(row, "latitude", "lat")), num(pick(row, "longitude", "lon"))
        mmsi = pick(row, "mmsi")
        if not mmsi or not in_area(lat, lon):
            continue
        t = parse_time(pick(row, "msgtime", "msgTime", "timestamp"))
        age = (NOW - t).total_seconds() / 60 if t else 0
        if age > MAX_AGE_MIN:
            continue
        sog = num(pick(row, "speedOverGround", "sog"))
        cog = num(pick(row, "courseOverGround", "cog"))
        hdg = num(pick(row, "trueHeading", "heading"))
        if hdg is not None and not 0 <= hdg < 360:
            hdg = None
        if cog is not None and not 0 <= cog < 360:
            cog = None
        if sog is not None and sog >= 102.2:
            sog = None
        length = num(pick(row, "shipLength", "length"))
        if length is None:
            a, b = num(pick(row, "dimensionA")), num(pick(row, "dimensionB"))
            length = (a or 0) + (b or 0) or None
        try:
            out.append(record(
                mmsi, lat, lon, sog, cog, hdg, num(pick(row, "shipType", "shiptype")),
                pick(row, "name", "shipName"), pick(row, "destination"), length,
                num(pick(row, "navigationalStatus", "navstat")), age,
            ))
        except (TypeError, ValueError):
            continue
    return out


# ---------------------------------------------------------------- Kystverket (NMEA)

def _bits(payload: str) -> str:
    out = []
    for ch in payload:
        v = ord(ch) - 48
        if v > 40:
            v -= 8
        out.append(format(v & 0x3F, "06b"))
    return "".join(out)


def _u(b: str, start: int, n: int) -> int | None:
    seg = b[start:start + n]
    return int(seg, 2) if len(seg) == n else None


def _s(b: str, start: int, n: int) -> int | None:
    v = _u(b, start, n)
    if v is None:
        return None
    return v - (1 << n) if v & (1 << (n - 1)) else v


def _text(b: str, start: int, n: int) -> str:
    chars = []
    for i in range(start, start + n, 6):
        v = _u(b, i, 6)
        if v is None:
            break
        chars.append(chr(v + 64) if v < 32 else chr(v))
    return clean("".join(chars))


def _pos(b, lon_at, lat_at):
    lon, lat = _s(b, lon_at, 28), _s(b, lat_at, 27)
    if lon is None or lat is None:
        return None, None
    lon, lat = lon / 600000.0, lat / 600000.0
    if abs(lon) > 180 or abs(lat) > 90:
        return None, None
    return lat, lon


def _sog(v):
    return None if v is None or v >= 1023 else v / 10.0


def _cog(v):
    return None if v is None or v >= 3600 else v / 10.0


def _hdg(v):
    return None if v is None or v >= 360 else v


def decode(payload: str) -> dict | None:
    """Dekoder AIS-meldingstypene Orion bruker: 1/2/3/18/19 (posisjon), 5/24 (statisk)."""
    b = _bits(payload)
    typ, mmsi = _u(b, 0, 6), _u(b, 8, 30)
    if not mmsi:
        return None
    if typ in (1, 2, 3):
        lat, lon = _pos(b, 61, 89)
        return {"k": "pos", "mmsi": mmsi, "lat": lat, "lon": lon, "navstat": _u(b, 38, 4),
                "sog": _sog(_u(b, 50, 10)), "cog": _cog(_u(b, 116, 12)), "hdg": _hdg(_u(b, 128, 9))}
    if typ in (18, 19):
        lat, lon = _pos(b, 57, 85)
        d = {"k": "pos", "mmsi": mmsi, "lat": lat, "lon": lon, "navstat": None,
             "sog": _sog(_u(b, 46, 10)), "cog": _cog(_u(b, 112, 12)), "hdg": _hdg(_u(b, 124, 9))}
        if typ == 19:
            d["static"] = {"name": _text(b, 143, 120), "type": _u(b, 263, 8),
                           "len": (_u(b, 271, 9) or 0) + (_u(b, 280, 9) or 0)}
        return d
    if typ == 5:
        return {"k": "static", "mmsi": mmsi, "static": {
            "name": _text(b, 112, 120), "type": _u(b, 232, 8),
            "len": (_u(b, 240, 9) or 0) + (_u(b, 249, 9) or 0), "dest": _text(b, 302, 120)}}
    if typ == 24:
        part = _u(b, 38, 2)
        if part == 0:
            return {"k": "static", "mmsi": mmsi, "static": {"name": _text(b, 40, 120)}}
        if part == 1:
            return {"k": "static", "mmsi": mmsi, "static": {
                "type": _u(b, 40, 8), "len": (_u(b, 132, 9) or 0) + (_u(b, 141, 9) or 0)}}
    return None


def listen_kystverket(seconds: int) -> tuple[dict, dict]:
    """Returnerer (posisjoner, statiske data) per MMSI fra strømmen."""
    positions: dict[int, dict] = {}
    statics: dict[int, dict] = {}
    frags: dict[str, list] = {}
    deadline = time.monotonic() + seconds
    lines = 0
    with socket.create_connection(KYSTVERKET, timeout=12) as sock:
        sock.settimeout(10)
        buf = b""
        while time.monotonic() < deadline:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            buf += chunk
            *rows, buf = buf.split(b"\n")
            for raw in rows:
                line = raw.decode("ascii", "ignore").strip()
                i = line.find("!")
                if i < 0:
                    continue
                parts = line[i:].split("*")[0].split(",")
                if len(parts) < 7 or not parts[0].endswith("VDM"):
                    continue
                lines += 1
                try:
                    count, num_, seq, payload = int(parts[1]), int(parts[2]), parts[3], parts[5]
                except ValueError:
                    continue
                if count > 1:
                    key = f"{seq}:{parts[4]}:{count}"
                    lst = frags.setdefault(key, [None] * count)
                    if num_ - 1 < count:
                        lst[num_ - 1] = payload
                    if None in lst:
                        continue
                    payload = "".join(lst)
                    frags.pop(key, None)
                try:
                    d = decode(payload)
                except Exception:
                    continue
                if not d:
                    continue
                if d.get("static"):
                    s = statics.setdefault(d["mmsi"], {})
                    s.update({k: v for k, v in d["static"].items() if v})
                if d["k"] == "pos" and in_area(d["lat"], d["lon"]):
                    d["t"] = time.time()
                    positions[d["mmsi"]] = d
                if len(frags) > 5000:
                    frags.clear()
    log(f"Kystverket: {lines} linjer, {len(positions)} posisjoner, {len(statics)} statiske på {seconds}s")
    return positions, statics


def from_kystverket(seconds: int, static_cache: dict) -> list[list]:
    positions, statics = listen_kystverket(seconds)
    today = NOW.date().toordinal()
    for mmsi, s in statics.items():
        old = static_cache.get(str(mmsi)) or {}
        old.update(s)
        old["d"] = today
        static_cache[str(mmsi)] = old
    out = []
    now = time.time()
    for mmsi, p in positions.items():
        s = static_cache.get(str(mmsi)) or {}
        if s:
            s["d"] = today
        out.append(record(mmsi, p["lat"], p["lon"], p["sog"], p["cog"], p["hdg"], s.get("type"),
                          s.get("name"), s.get("dest"), s.get("len"), p["navstat"], (now - p["t"]) / 60))
    return out


# ---------------------------------------------------------------- hovedløp

def prioritize(ships: list[list]) -> list[list]:
    """Ved for mange fartøy: behold de i fart og de store først."""
    if len(ships) <= MAX_SHIPS:
        return ships
    ships.sort(key=lambda r: (-(1 if (r[3] or 0) >= 0.5 else 0), -(r[9] or 0)))
    return ships[:MAX_SHIPS]


def summary(ships: list[list]) -> dict:
    cats = {}
    for r in ships:
        c = category(r[6])
        cats[c] = cats.get(c, 0) + 1
    return {"total": len(ships), "moving": sum(1 for r in ships if (r[3] or 0) >= 0.5), "byCat": cats}


def category(t) -> str:
    if t is None:
        return "ukjent"
    t = int(t)
    if t == 30:
        return "fiske"
    if t in (31, 32, 33, 34, 50, 51, 52, 53, 54, 55, 58, 59):
        return "tjeneste"
    if t == 35:
        return "militaer"
    if t in (36, 37):
        return "fritid"
    if 40 <= t <= 49 or 60 <= t <= 69:
        return "passasjer"
    if 70 <= t <= 79:
        return "last"
    if 80 <= t <= 89:
        return "tank"
    if 90 <= t <= 99:
        return "offshore"
    return "annet"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--previous")
    ap.add_argument("--static", help="mellomlager for navn/type (leses og skrives)")
    ap.add_argument("--listen", type=int, default=75, help="sekunder å lytte på Kystverket-strømmen")
    args = ap.parse_args()

    static_cache = {}
    if args.static and os.path.exists(args.static):
        try:
            with open(args.static, encoding="utf-8") as f:
                static_cache = json.load(f)
        except (OSError, ValueError):
            static_cache = {}

    ships, source, errors = None, None, []
    cid = os.environ.get("BARENTSWATCH_CLIENT_ID", "").strip()
    secret = os.environ.get("BARENTSWATCH_CLIENT_SECRET", "").strip()
    start = time.monotonic()
    if cid and secret:
        try:
            ships, source = from_barentswatch(cid, secret), "BarentsWatch AIS"
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            errors.append(f"BarentsWatch: {type(e).__name__}: {e}"[:200])
    if not ships:
        try:
            ships, source = from_kystverket(args.listen, static_cache), "Kystverket AIS"
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            errors.append(f"Kystverket: {type(e).__name__}: {e}"[:200])

    # Østersjøen fra Digitraffic – fyller inn fartøy BarentsWatch/Kystverket ikke har
    try:
        baltic = from_digitraffic()
        known = {r[0] for r in ships or []}
        extra = [r for r in baltic if r[0] not in known]
        log(f"Digitraffic: {len(baltic)} fartøy, {len(extra)} nye")
        if extra:
            ships = (ships or []) + extra
            source = f"{source} + Digitraffic" if source else "Digitraffic AIS"
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        errors.append(f"Digitraffic: {type(e).__name__}: {e}"[:200])

    if ships:
        ships = prioritize(ships)
        doc = {"generated": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": source, "count": len(ships),
               "fields": FIELDS, "summary": summary(ships), "ships": ships, "errors": errors}
    else:
        doc = None
        if args.previous and os.path.exists(args.previous):
            try:
                with open(args.previous, encoding="utf-8") as f:
                    doc = json.load(f)
                doc["errors"] = errors + ["Viser forrige kjøring"]
            except (OSError, ValueError):
                doc = None
        if doc is None:
            doc = {"generated": None, "source": None, "count": 0, "fields": FIELDS,
                   "summary": {"total": 0, "moving": 0, "byCat": {}}, "ships": [], "errors": errors}

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))

    if args.static:
        cutoff = NOW.date().toordinal() - STATIC_KEEP_DAYS
        static_cache = {k: v for k, v in static_cache.items() if v.get("d", 0) >= cutoff}
        with open(args.static, "w", encoding="utf-8") as f:
            json.dump(static_cache, f, ensure_ascii=False, separators=(",", ":"))

    ms = int((time.monotonic() - start) * 1000)
    named = sum(1 for r in doc["ships"] if r[7])
    print(f"Skip: {doc['count']} fartøy ({named} med navn) fra {doc['source']} på {ms} ms; "
          f"{doc['summary']}; feil: {errors}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
