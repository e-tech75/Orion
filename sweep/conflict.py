#!/usr/bin/env python3
"""
Krig og konflikt – etterarbeid i sweepen (kjøres etter sweep.py, som watch.py).

Kilder:
  - Konfliktsoner: Wikipedia «List of ongoing armed conflicts» (CC BY-SA 4.0), hentes hver 12. time.
    Hver konflikt har nivå etter dødstall siste år: stor krig (≥ 10 000), krig (1 000–9 999),
    konflikt (100–999), trefninger (10–99). Landene i «Location» får høyeste nivå de er med i.
  - Kamphandlinger: GDELT 2.0 Events (fri bruk med kildehenvisning), nye filer hvert kvarter.
    Bare militær vold (CAMEO 19x/20x, bombe- og attentater) med væpnede aktører eller tydelige
    krigshandlinger (artilleri, luftangrep). Samles per sted siste 24 t; bare steder med minst
    tre ulike artikler blir hendelser.

Skriver:
  - conflict.json: rullerende GDELT-utvalg (26 t) og sonene, til neste runde.
  - snapshot.json: hendelser med kind «conflict», «conflictZones» og kildestatus «konflikt».
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sweep as core  # noqa: E402

NOW = core.NOW
UA = core.USER_AGENT
HERE = os.path.dirname(os.path.abspath(__file__))

WIKI = ("https://en.wikipedia.org/w/api.php?action=parse&page=List_of_ongoing_armed_conflicts"
        "&prop=wikitext&format=json&formatversion=2")
GDELT_LAST = "http://data.gdeltproject.org/gdeltv2/lastupdate.txt"
GDELT_FILE = "http://data.gdeltproject.org/gdeltv2/{ts}.export.CSV.zip"

ZONE_MAX_AGE_H = 12
KEEP_H = 26
WINDOW_H = 24
MAX_FILES = 16          # per runde (4 t); første runde tar 6 t
MIN_ARTICLES = 3
MAX_EVENTS = 80

# Nivå på sonene: 4 stor krig, 3 krig, 2 konflikt, 1 trefninger
LEVELS = [("major war", 4), ("minor war", 3), ("conflicts", 2), ("skirmish", 1)]
ZONE_VER = 4   # økes når tolkningen av Wikipedia endres, så lagrede soner hentes på nytt
CRIME = re.compile(r"drug war|cartel|narco|gang war|gang violence|organi[sz]ed crime", re.I)
LEVEL_TEXT = {4: "Stor krig", 3: "Krig", 2: "Væpnet konflikt", 1: "Trefninger"}

ARMED = {"MIL", "REB", "INS", "SEP", "UAF"}
# Hendelseskoder som er krigshandlinger uansett hvem som er nevnt
WAR_CODES = {"194", "195", "1951", "1952", "196", "200", "201", "202", "203", "204", "2041", "2042"}
CODE_TEXT = [
    ("195", "Luftangrep"), ("194", "Artilleri og stridsvogner"), ("196", "Brudd på våpenhvile"),
    ("193", "Kamper"), ("190", "Militære angrep"), ("191", "Blokade"), ("192", "Okkupasjon"),
    ("20", "Massevold"), ("183", "Bombeangrep"), ("186", "Attentat"), ("18", "Angrep"), ("19", "Kamphandlinger"),
]

# Norske landnavn for titlene (resten står på engelsk)
NB = {
    "UA": "Ukraina", "RU": "Russland", "SD": "Sudan", "SS": "Sør-Sudan", "MM": "Myanmar", "IL": "Israel",
    "PS": "Palestina", "LB": "Libanon", "SY": "Syria", "YE": "Jemen", "IQ": "Irak", "IR": "Iran",
    "SO": "Somalia", "ET": "Etiopia", "CD": "DR Kongo", "CG": "Kongo", "ML": "Mali", "BF": "Burkina Faso",
    "NE": "Niger", "NG": "Nigeria", "PK": "Pakistan", "AF": "Afghanistan", "IN": "India", "CO": "Colombia",
    "MX": "Mexico", "HT": "Haiti", "CM": "Kamerun", "MZ": "Mosambik", "CF": "Den sentralafrikanske republikk",
    "LY": "Libya", "EG": "Egypt", "TR": "Tyrkia", "AM": "Armenia", "AZ": "Aserbajdsjan", "VE": "Venezuela",
    "EC": "Ecuador", "PH": "Filippinene", "TH": "Thailand", "CN": "Kina", "TW": "Taiwan", "KP": "Nord-Korea",
    "KR": "Sør-Korea", "GE": "Georgia", "BY": "Belarus", "XK": "Kosovo", "RS": "Serbia", "TD": "Tsjad",
    "KE": "Kenya", "DZ": "Algerie", "MA": "Marokko", "SA": "Saudi-Arabia", "US": "USA", "GB": "Storbritannia",
    "BD": "Bangladesh", "JO": "Jordan", "PE": "Peru", "BR": "Brasil", "BI": "Burundi", "RW": "Rwanda",
    "UG": "Uganda", "TN": "Tunisia", "MR": "Mauritania", "ER": "Eritrea", "DJ": "Djibouti", "TJ": "Tadsjikistan",
    "KG": "Kirgisistan", "ID": "Indonesia", "PG": "Papua Ny-Guinea", "NO": "Norge", "SE": "Sverige",
    "FI": "Finland", "DK": "Danmark", "DE": "Tyskland", "FR": "Frankrike", "PL": "Polen", "AE": "De forente arabiske emirater",
    "QA": "Qatar", "KW": "Kuwait", "BH": "Bahrain", "OM": "Oman", "GT": "Guatemala", "HN": "Honduras",
    "SV": "El Salvador", "BJ": "Benin", "TG": "Togo", "GH": "Ghana", "CI": "Elfenbenskysten", "SN": "Senegal",
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return None


def age_h(ts: str | None) -> float:
    t = core.parse_time(ts)
    return 1e9 if t is None else (NOW - t).total_seconds() / 3600


# ---------------------------------------------------------------- landnavn → ISO

class Names:
    ALIASES = {
        "gaza strip": "PS", "gaza": "PS", "west bank": "PS", "state of palestine": "PS", "palestinian territories": "PS",
        "democratic republic of the congo": "CD", "dr congo": "CD", "drc": "CD", "congo-kinshasa": "CD",
        "republic of the congo": "CG", "congo-brazzaville": "CG", "ivory coast": "CI", "côte d'ivoire": "CI",
        "burma": "MM", "east timor": "TL", "north korea": "KP", "south korea": "KR", "russia": "RU",
        "united states": "US", "usa": "US", "united kingdom": "GB", "uk": "GB", "syria": "SY", "iran": "IR",
        "turkey": "TR", "türkiye": "TR", "kosovo": "XK", "somaliland": "SO", "western sahara": "EH",
        "sahrawi arab democratic republic": "EH", "laos": "LA", "vietnam": "VN", "czech republic": "CZ",
        "eswatini": "SZ", "swaziland": "SZ", "cape verde": "CV", "taiwan": "TW", "transnistria": "MD",
        "abkhazia": "GE", "south ossetia": "GE", "kashmir": "IN", "jammu and kashmir": "IN",
        "nagorno-karabakh": "AZ", "crimea": "UA", "donbas": "UA", "macedonia": "MK", "the gambia": "GM",
        "the bahamas": "BS", "south sudan": "SS", "central african republic": "CF",
    }

    def __init__(self):
        self.by = dict(self.ALIASES)
        for c in load(os.path.join(HERE, "countries.json")) or []:
            for n in c.get("n", []):
                if c.get("iso"):
                    self.by.setdefault(n.lower(), c["iso"])

    def iso(self, name: str | None) -> str | None:
        if not name:
            return None
        n = re.sub(r"\s+", " ", name).strip().lower()
        n = re.sub(r"^the ", "", n) if n not in self.by else n
        return self.by.get(n)


# ---------------------------------------------------------------- Wikipedia: konfliktsoner

def _clean(s: str) -> str:
    s = re.sub(r"<ref[^>/]*/>", "", s)
    s = re.sub(r"<ref[^>]*>.*?</ref>", "", s, flags=re.S)
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    return s


def _plain(s: str) -> str:
    """Wikitekst → ren tekst: lenker til lenketekst, maler og formatering fjernet."""
    s = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]", r"\1", s)
    for _ in range(3):
        s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = re.sub(r"'''?|<[^>]+>", "", s)
    return re.sub(r"\s+", " ", s).strip(" *:;")


def _link_text(s: str) -> str:
    """Konfliktnavnet: første toppnivåpunkt i en treliste, ellers hele cellen."""
    for line in s.split("\n"):
        line = line.strip()
        if re.match(r"^\*(?!\*)", line):
            t = _plain(line[1:])
            if t:
                return t
    return _plain(s)


def _number(s: str) -> int | None:
    s = re.sub(r"\{\{\s*nts\s*\|\s*([\d,.]+)[^}]*\}\}", r"\1", s, flags=re.I)
    s = re.sub(r"\{\{[^}]*\}\}", "", s)
    nums = [int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", s) if x.replace(",", "").isdigit()]
    nums = [n for n in nums if n < 10_000_000]
    return max(nums) if nums else None


def _strip_attr(part: str) -> str:
    """«style=... | innhold» → «innhold»."""
    if "|" in part:
        head, rest = part.split("|", 1)
        if "=" in head and "[[" not in head and "{{" not in head:
            return rest
    return part


def _cells(row: str) -> list[str]:
    """Celler i en tabellrad (også overskriftsrad). En celle kan gå over flere linjer (trelister)."""
    cells: list[str] = []
    for line in row.split("\n"):
        st = line.strip()
        if st.startswith("|-") or st.startswith("|}") or st.startswith("{|"):
            continue
        if st.startswith("|") or st.startswith("!"):
            for part in re.split(r"\s*(?:\|\||!!)\s*", st[1:]):
                cells.append(_strip_attr(part).strip())
        elif cells:
            cells[-1] += "\n" + st
    return cells


def _deaths_level(d: int | None) -> int:
    if d is None:
        return 1
    return 4 if d >= 10_000 else 3 if d >= 1_000 else 2 if d >= 100 else 1


def _deaths_by_country(text: str, names: Names) -> dict[str, int]:
    """Dødstall per land siste år i tabellen «Deaths by country» (ACLED-basert)."""
    i = text.find("Deaths by country")
    if i < 0:
        return {}
    m = re.search(r"\{\|.*?\n\|\}", text[i:], flags=re.S)
    if not m:
        return {}
    out: dict[str, int] = {}
    for row in re.split(r"\n\|-[^\n]*", m.group(0)):
        if re.search(r"^\s*!", row, flags=re.M):
            continue
        cells = _cells(row)
        if len(cells) < 3:
            continue
        pairs = cells[1:]
        if len(pairs) % 2:
            continue
        country, dead = pairs[-2], _number(pairs[-1])
        fm = re.search(r"\{\{\s*flag\s*\|\s*([^|}]+)|\[\[([^\]|]+)", country)
        iso = names.iso(fm.group(1) or fm.group(2)) if fm else None
        if iso and dead is not None:
            out[iso] = dead
    log(f"Dødstall per land: {len(out)} land")
    return out


def zones(names: Names) -> dict:
    raw = json.loads(get(WIKI).decode("utf-8"))
    text = _clean(raw["parse"]["wikitext"])
    out: dict[str, dict] = {}
    conflicts = 0
    deaths = _deaths_by_country(text, names)
    # Nivåene er ===underoverskrifter=== under «List of current wars and conflicts»
    heads_all = list(re.finditer(r"^=+\s*(.*?)\s*=+\s*$", text, flags=re.M))
    for k, m in enumerate(heads_all):
        title = m.group(1).lower()
        lvl = next((v for key, v in LEVELS if title.startswith(key)), None)
        if lvl is None:
            continue
        end = heads_all[k + 1].start() if k + 1 < len(heads_all) else len(text)
        body = text[m.end():end]
        for table in re.findall(r"\{\|.*?\n\|\}", body, flags=re.S):
            rows = re.split(r"\n\|-[^\n]*", table)
            head_row = next((r for r in rows if re.search(r"^\s*!", r, flags=re.M)), "")
            heads = [_plain(h).lower() for h in _cells("\n".join(l for l in head_row.split("\n") if l.strip().startswith("!")))]

            def col(*keys):
                exact = next((i for i, h in enumerate(heads) if h in keys), None)
                return exact if exact is not None else next((i for i, h in enumerate(heads) if any(x in h for x in keys)), None)
            i_start, i_name, i_loc = col("start of conflict", "start"), col("conflict"), col("location")
            i_dead = [i for i, h in enumerate(heads) if ("fatalities" in h or "deaths" in h) and "cumulative" not in h]
            for row in rows:
                if re.search(r"^\s*!", row, flags=re.M):
                    continue
                cells = _cells(row)
                if heads and 0 < len(cells) < len(heads):
                    # Startår slått sammen over flere rader (rowspan): cellene forskyves
                    cells = [""] * (len(heads) - len(cells)) + cells
                if i_name is None or i_loc is None or len(cells) <= max(i_name, i_loc):
                    continue
                name = _link_text(cells[i_name])
                loc = cells[i_loc]
                # Land i rekkefølge; kursiv (''…'') betyr indirekte involvert
                isos, indirect = [], set()
                for fm in re.finditer(r"\{\{\s*flag(?:country|icon|deco)?\s*\|\s*([^|}]+)[^}]*\}\}|\[\[([^\]|]+)", loc, flags=re.I):
                    iso = names.iso(fm.group(1) or fm.group(2))
                    if iso and iso not in isos:
                        isos.append(iso)
                        if loc[max(0, fm.start() - 2):fm.start()] == "''":
                            indirect.add(iso)
                if not isos or not name:
                    continue
                dead = _number(cells[i_dead[-1]]) if i_dead and len(cells) > i_dead[-1] else None
                yr = _number(cells[i_start]) if i_start is not None and len(cells) > i_start else None
                conflicts += 1
                crime = bool(CRIME.search(name))
                for n_iso, iso in enumerate(isos):
                    # Hovedlandet får konfliktens nivå; øvrige land etter egne dødstall (smitte, deltakelse)
                    known = deaths.get(iso)
                    if n_iso == 0:
                        own = lvl
                    elif crime and known is None:
                        continue    # narkokrig sprer seg ikke til naboland uten egne tall (f.eks. Fransk Guyana → Frankrike)
                    else:
                        own = min(lvl, _deaths_level(known))
                    if iso in indirect and n_iso > 0:
                        own = min(own, 1)
                    z = out.setdefault(iso, {"lvl": 0, "nk": 0, "c": []})
                    # Krig og narkokrig er to kategorier med hvert sitt nivå
                    key = "nk" if crime else "lvl"
                    z[key] = max(z[key], own)
                    if len(z["c"]) < 6:
                        item = {"n": name[:80], "lvl": lvl, "yr": yr, "d": dead}
                        if crime:
                            item["k"] = 1
                        z["c"].append(item)
    for z in out.values():
        z["c"].sort(key=lambda c: (c.get("k", 0), -c["lvl"], -(c["d"] or 0)))
    log(f"Konfliktsoner (Wikipedia): {conflicts} konflikter i {len(out)} land")
    return out


# ---------------------------------------------------------------- GDELT: kamphandlinger

def _ts(t: dt.datetime) -> str:
    return t.strftime("%Y%m%d%H%M%S")


def _code_text(code: str) -> str:
    return next((txt for c, txt in CODE_TEXT if code.startswith(c)), "Kamphandlinger")


def gdelt_new(last_done: str | None) -> tuple[list[list], str | None]:
    """Nye GDELT-filer siden [last_done]; returnerer utvalgte rader og siste tidsstempel."""
    line = get(GDELT_LAST, 30).decode("utf-8").split("\n")[0]
    m = re.search(r"/(\d{14})\.export\.CSV\.zip", line)
    if not m:
        raise RuntimeError(f"GDELT lastupdate: {line[:120]}")
    latest = dt.datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)
    done = dt.datetime.strptime(last_done, "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc) if last_done else None
    stamps = []
    t = latest
    limit = MAX_FILES if done else 24
    while len(stamps) < limit and (done is None or t > done):
        stamps.append(t)
        t -= dt.timedelta(minutes=15)
    rows, ok = [], 0
    for t in reversed(stamps):
        try:
            data = get(GDELT_FILE.format(ts=_ts(t)), 60)
        except Exception as e:  # noqa: BLE001  (enkelte filer mangler hos GDELT)
            log(f"GDELT {_ts(t)}: {e}")
            continue
        ok += 1
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            text = z.read(z.namelist()[0]).decode("utf-8", "replace")
        for r in csv.reader(io.StringIO(text), delimiter="\t"):
            if len(r) < 61:
                continue
            root, code = r[28], r[26]
            if root not in ("18", "19", "20"):
                continue
            if root == "18" and not code.startswith(("183", "186")):
                continue
            armed = r[12] in ARMED or r[22] in ARMED or r[13] in ARMED or r[23] in ARMED
            if not (armed or code in WAR_CODES or root == "20"):
                continue
            if r[25] != "1":  # bare hovedhendelsen i artikkelen
                continue
            try:
                lat, lon = float(r[56]), float(r[57])
                sources, articles = int(r[32] or 0), int(r[33] or 0)
            except ValueError:
                continue
            gtype = r[51]
            rows.append([round(lat, 3), round(lon, 3), code, sources, articles, r[52][:90], r[58] or "",
                         gtype, r[59], r[60][:300]])
    log(f"GDELT: {ok}/{len(stamps)} nye filer, {len(rows)} relevante rader")
    return rows, _ts(latest) if ok else last_done


def clusters(rows: list[list], names: Names, zone_isos: set[str] | None = None) -> tuple[list[dict], dict]:
    """Steder med kamphandlinger. Utenfor kjente konfliktsoner kreves mer omtale (historiske artikler, retorikk)."""
    cutoff = _ts(NOW - dt.timedelta(hours=WINDOW_H))
    groups: dict[str, dict] = {}
    by_country: dict[str, int] = {}
    for lat, lon, code, sources, articles, place, fid, gtype, added, url in rows:
        if added < cutoff:
            continue
        country = place.split(",")[-1].strip() if place else ""
        iso = names.iso(country)
        if iso:
            by_country[iso] = by_country.get(iso, 0) + max(1, sources)
        if gtype == "1" or not url:   # landets midtpunkt sier ingenting om hvor
            continue
        key = fid or f"{round(lat * 4) / 4},{round(lon * 4) / 4}"
        g = groups.setdefault(key, {"lat": lat, "lon": lon, "place": place, "iso": iso, "urls": {}, "codes": {},
                                    "w": 0, "first": added, "root20": False})
        g["urls"][url] = g["urls"].get(url, 0) + max(1, sources)
        g["codes"][code] = g["codes"].get(code, 0) + max(1, sources)
        g["w"] += max(1, sources)
        g["first"] = min(g["first"], added)
        g["root20"] |= code.startswith("20")
    events = []
    for key, g in groups.items():
        if len(g["urls"]) < MIN_ARTICLES:
            continue
        code = max(g["codes"].items(), key=lambda x: x[1])[0]
        w = g["w"]
        if zone_isos and g["iso"] not in zone_isos and (w < 30 or len(g["urls"]) < 2 * MIN_ARTICLES):
            continue
        sev = 3 if w >= 60 or (g["root20"] and w >= 25) else 2 if w >= 20 else 1
        place_parts = [p.strip() for p in g["place"].split(",") if p.strip()]
        where = place_parts[0] if place_parts else "Ukjent sted"
        country = NB.get(g["iso"] or "", place_parts[-1] if len(place_parts) > 1 else "")
        top = max(g["urls"].items(), key=lambda x: x[1])[0]
        domains = []
        for u in sorted(g["urls"], key=lambda u: -g["urls"][u]):
            d = urllib.parse.urlparse(u).netloc.removeprefix("www.")
            if d and d not in domains:
                domains.append(d)
        ev = core.event(
            id=f"konflikt:{key}", kind="conflict", source="GDELT",
            title=f"{_code_text(code)}: {where}" + (f", {country}" if country and country != where else ""),
            summary=f"{len(g['urls'])} artikler siste døgn · " + ", ".join(domains[:3]),
            detail=("Samlet fra nyhetsartikler som omtaler voldshandlinger med væpnede aktører på dette stedet "
                    "siste 24 timer (GDELT). Automatisk koding kan ta feil – les kildene."),
            lat=g["lat"], lon=g["lon"],
            time=dt.datetime.strptime(g["first"], "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc),
            url=top,
        )
        ev["severity"] = sev
        ev["score"] = round(core.score(ev), 2)
        ev["weight"] = w
        events.append(ev)
    events.sort(key=lambda e: e["weight"], reverse=True)
    for e in events:
        e.pop("weight", None)
    return events[:MAX_EVENTS], by_country


# ---------------------------------------------------------------- ustabilitetsindeks

WAR_PTS = {4: 50, 3: 38, 2: 25, 1: 12}
NARCO_PTS = {4: 38, 3: 28, 2: 18, 1: 9}
EVENT_PTS = {3: 8, 2: 3, 1: 1}
EVENT_KINDS = {"warning", "storm", "quake", "avalanche", "disaster"}
HIST_DAYS = 30


class LandGrid:
    """Grovt 1°-rutenett land → ISO, for å knytte hendelser til land."""

    def __init__(self):
        g = load(os.path.join(HERE, "landgrid.json")) or {"rows": []}
        self.rows = g["rows"]

    def at(self, lat: float | None, lon: float | None) -> str | None:
        if lat is None or lon is None or not self.rows:
            return None
        for dy, dx in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):   # kystnære hendelser til havs
            y = int((lat + 90) // 1) + dy
            x = int(((lon + 180) % 360) // 1) - 180 + dx
            if 0 <= y < len(self.rows):
                for start, n, iso in self.rows[y]:
                    if start <= x < start + n:
                        return iso
        return None


def instability(zones: dict, act: dict, events: list[dict], hist: dict) -> dict:
    """Orions ustabilitetsindeks 0–100 per land: krig/narkokrig, kamphandlinger, hendelser og sårbarhet."""
    grid = LandGrid()
    ev_pts: dict[str, float] = {}
    for e in events:
        if e.get("kind") not in EVENT_KINDS:
            continue
        iso = grid.at(e.get("lat"), e.get("lon"))
        if iso:
            ev_pts[iso] = ev_pts.get(iso, 0) + EVENT_PTS.get(e.get("severity", 1), 1)
    gdp = {c["iso"]: c.get("g") for c in (load(os.path.join(HERE, "countries.json")) or []) if c.get("iso")}
    today = NOW.strftime("%Y%m%d")
    cutoff = (NOW - dt.timedelta(days=HIST_DAYS)).strftime("%Y%m%d")
    out = {}
    for iso in gdp:
        z = zones.get(iso) or {}
        k = max(WAR_PTS.get(z.get("lvl", 0), 0), NARCO_PTS.get(z.get("nk", 0), 0))
        a = act.get(iso, 0)
        fights = 20 * min(1.0, math.log1p(a) / math.log1p(30))
        if not z.get("lvl") and not z.get("nk"):
            fights *= 0.25      # uten aktiv konflikt er omtalen mest mediestøy (store medieland som USA)
        fights = round(fights)
        h = round(min(15.0, ev_pts.get(iso, 0)))
        g = gdp.get(iso)
        if g:
            v = round(15 * max(0.0, min(1.0, (math.log10(50_000) - math.log10(max(g, 1))) / (math.log10(50_000) - math.log10(500)))))
        else:
            v = 7
        score = min(100, k + fights + h + v)
        series = [p for p in hist.get(iso, []) if p[0] >= cutoff and p[0] != today] + [[today, score]]
        hist[iso] = series
        week = next((p[1] for p in series if p[0] >= (NOW - dt.timedelta(days=7)).strftime("%Y%m%d")), score)
        out[iso] = {"s": score, "k": k, "a": fights, "h": h, "v": v, "t7": score - week, "h30": [p[1] for p in series]}
    for iso in list(hist):
        if iso not in gdp:
            hist.pop(iso)
    return out


# ---------------------------------------------------------------- hovedprogram

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--out", required=True, help="conflict.json (rullerende tilstand)")
    ap.add_argument("--previous")
    ap.add_argument("--previous-snapshot")
    a = ap.parse_args()

    t0 = time.time()
    names = Names()
    prev = load(a.previous) or {}
    errors = []

    zone_doc = prev.get("zones") or {}
    zone_time = prev.get("zonesTime")
    if not zone_doc or age_h(zone_time) >= ZONE_MAX_AGE_H or prev.get("zonesVer") != ZONE_VER:
        try:
            got = zones(names)
            if len(got) >= 10:      # vern mot en ødelagt side
                zone_doc, zone_time = got, core.iso(NOW)
            else:
                errors.append(f"Wikipedia: bare {len(got)} land funnet")
        except Exception as e:  # noqa: BLE001
            errors.append(f"Wikipedia: {e}"[:200])
            log("Wikipedia feilet:", e)

    keep_from = _ts(NOW - dt.timedelta(hours=KEEP_H))
    rows = [r for r in prev.get("rows", []) if len(r) == 10 and r[8] >= keep_from]
    last = prev.get("last")
    try:
        new, last = gdelt_new(last)
        rows += new
    except Exception as e:  # noqa: BLE001
        errors.append(f"GDELT: {e}"[:200])
        log("GDELT feilet:", e)
    events, by_country = clusters(rows, names, {k for k, v in (zone_doc or {}).items() if max(v.get("lvl", 0), v.get("nk", 0)) >= 2})

    with open(a.out, "w", encoding="utf-8") as f:
        json.dump({"generated": core.iso(NOW), "last": last, "zonesTime": zone_time, "zonesVer": ZONE_VER, "zones": zone_doc,
                   "rows": rows, "hist": prev.get("hist") or {}}, f, ensure_ascii=False, separators=(",", ":"))

    snap = load(a.snapshot)
    if not snap:
        log("Konflikt: mangler snapshot")
        return 0
    prev_snap = load(a.previous_snapshot) or {}
    prev_ids = {e["id"] for e in prev_snap.get("events", [])}
    snap["events"] = [e for e in snap.get("events", []) if e.get("kind") != "conflict"] + events
    snap["events"].sort(key=lambda e: e.get("score", 0), reverse=True)
    # Sonene: nivå, konflikter og nyhetsvolum siste døgn per land
    zs = {}
    for iso, z in zone_doc.items():
        zs[iso] = {"lvl": z.get("lvl", 0), "c": z["c"], "act": by_country.get(iso, 0)}
        if z.get("nk"):
            zs[iso]["nk"] = z["nk"]
    snap["conflictZones"] = zs
    # Ustabilitetsindeks per land, med døgnhistorikk i conflict.json
    hist = prev.get("hist") or {}
    snap["instability"] = instability(zs, by_country, snap.get("events", []), hist)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump({"generated": core.iso(NOW), "last": last, "zonesTime": zone_time, "zonesVer": ZONE_VER, "zones": zone_doc,
                   "rows": rows, "hist": hist}, f, ensure_ascii=False, separators=(",", ":"))
    delta = snap.get("delta") or {}
    if prev_snap:
        delta.setdefault("new", [])
        delta["new"] += [e["id"] for e in events if e["id"] not in prev_ids]
    snap["delta"] = delta
    snap.setdefault("sources", {})["konflikt"] = {
        "ok": not errors, "ms": int((time.time() - t0) * 1000), "count": len(events),
        **({"error": "; ".join(errors)[:240]} if errors else {}),
    }
    with open(a.snapshot, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
    log(f"Konflikt: {len(events)} hendelser, {len(zs)} soner, {len(rows)} rader i lager, feil: {errors}")
    for e in events[:12]:
        log("  ", e["severity"], e["title"], "–", e["summary"][:90])
    for iso, z in sorted(zs.items(), key=lambda x: -max(x[1]["lvl"], x[1].get("nk", 0)))[:25]:
        log("   sone", iso, LEVEL_TEXT.get(z["lvl"], "-"), "| narko", z.get("nk", 0), "|", "; ".join(c["n"] for c in z["c"][:2]), "| akt", z["act"])
    top = sorted(snap["instability"].items(), key=lambda x: -x[1]["s"])
    log("Ustabilitet topp:", ", ".join(f"{k} {v['s']}" for k, v in top[:15]))
    log("Ustabilitet utvalg:", {k: snap["instability"].get(k) for k in ("NO", "SE", "FR", "MX", "US", "UA")})
    return 0


if __name__ == "__main__":
    sys.exit(main())
