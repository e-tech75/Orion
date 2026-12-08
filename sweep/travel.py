#!/usr/bin/env python3
"""
Reiseråd per land fra åpne, maskinlesbare kilder: Canada (Global Affairs Canada), USA (State Department)
og Storbritannia (FCDO via GOV.UK Content API).
UDs egne reiseråd finnes ikke som åpne data – appen lenker til UD.

Skrives inn i snapshot.json som
  "travel": {"at": "...", "c": {"UA": {"ca": 3, "car": 0, "cs": "ukraine", "cd": "2026-12-01", "us": 4, "uu": "ukr"}}}
ca: 0 vanlige forholdsregler, 1 svært forsiktig, 2 unngå unødvendige reiser, 3 unngå alle reiser; car: regionale råd.
us: nivå 1–4. uk: 0 ingen fraråding, 1 deler av landet, 2 unngå unødvendige reiser, 3 unngå alle reiser; ukr: regionale råd. Hentes på nytt hver 3. time, ellers gjenbrukes forrige runde.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
import urllib.request

UA = "Orion/1.0 (+https://github.com/e-tech75/orion)"
CA_URL = "https://data.international.gc.ca/travel-voyage/index-alpha-eng.json"
US_URL = "https://cadataapi.state.gov/api/TravelAdvisories"
UK_INDEX = "https://www.gov.uk/api/content/foreign-travel-advice"
UK_PAGE = "https://www.gov.uk/api/content/foreign-travel-advice/{}"
MAX_AGE_H = 3
HERE = os.path.dirname(os.path.abspath(__file__))

# Navn i USAs titler som ikke er like Canadas/landfilens engelske navn
US_ALIASES = {
    "burma": "MM", "cote d ivoire": "CI", "democratic republic of the congo": "CD", "republic of the congo": "CG",
    "the gambia": "GM", "gambia": "GM", "north korea": "KP", "south korea": "KR", "laos": "LA", "russia": "RU",
    "syria": "SY", "iran": "IR", "vietnam": "VN", "eswatini": "SZ", "czechia": "CZ", "czech republic": "CZ",
    "turkey": "TR", "turkiye": "TR", "bahamas": "BS", "the bahamas": "BS", "micronesia": "FM", "cabo verde": "CV",
    "timor leste": "TL", "east timor": "TL", "macau": "MO", "hong kong": "HK", "mainland china": "CN", "china": "CN",
    "taiwan": "TW", "israel the west bank and gaza": "IL", "kosovo": "XK", "north macedonia": "MK", "moldova": "MD",
    "brunei": "BN", "bolivia": "BO", "venezuela": "VE", "tanzania": "TZ", "palestinian territories": "PS",
    "israel": "IL", "united kingdom": "GB", "gaza": "PS", "the west bank": "PS", "west bank": "PS", "cote divoire": "CI",
    "the kyrgyz republic": "KG", "kyrgyz republic": "KG", "naoero": "NR", "republic of congo": "CG", "saint vincent and the grenadines": "VC", "saint kitts and nevis": "KN",
    "sao tome and principe": "ST", "curacao": "CW", "vatican city": "VA", "holy see": "VA",
}


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode("utf-8-sig", "replace"))


def name_index(ca: dict) -> dict:
    idx = {}
    try:
        with open(os.path.join(HERE, "countries.json"), encoding="utf-8") as f:
            for c in json.load(f):
                iso = c.get("iso")
                names = c.get("n") or []
                for n in ([names] if isinstance(names, str) else names):
                    if iso and n:
                        idx[norm(n)] = iso
    except Exception:  # noqa: BLE001
        pass
    for iso, c in ca.items():
        for k in (c.get("country-eng"), (c.get("eng") or {}).get("name")):
            if k:
                idx[norm(k)] = iso
    idx.update(US_ALIASES)
    return idx


def fetch() -> tuple[dict, list[str]]:
    out: dict = {}
    errors: list[str] = []
    ca: dict = {}
    try:
        ca = get_json(CA_URL).get("data", {})
        for iso, c in ca.items():
            if not isinstance(c, dict) or len(iso) != 2:
                continue
            e = {"ca": int(c.get("advisory-state") or 0), "car": 1 if c.get("has-regional-advisory") else 0}
            slug = (c.get("eng") or {}).get("url-slug")
            if slug:
                e["cs"] = slug
            date = ((c.get("date-published") or {}).get("date") or "")[:10]
            if date:
                e["cd"] = date
            out[iso.upper()] = e
    except Exception as ex:  # noqa: BLE001
        errors.append(f"Canada: {ex}")
    try:
        idx = name_index(ca)
        unmatched = []
        for a in get_json(US_URL):
            title = a.get("Title") or ""
            m = re.match(r"\s*(.+?)\s*-\s*Level\s*(\d)", title)
            if not m:
                print("USA ukjent tittel:", title[:80])
                continue
            name, lvl = re.sub(r"\s+Travel Advisory$", "", m.group(1)), int(m.group(2))
            key = norm(name)
            iso = idx.get(key) or idx.get(norm(re.sub(r"\(.*?\)", "", name)))
            if not iso:
                unmatched.append(name)
                continue
            e = out.setdefault(iso, {})
            e["us"] = max(lvl, e.get("us", 0))
            link = re.search(r"destination\.([a-z0-9-]+)\.html", a.get("Link") or "")
            if link:
                e["uu"] = link.group(1)
        if unmatched:
            print("USA uten treff:", ", ".join(unmatched[:40]))
    except Exception as ex:  # noqa: BLE001
        errors.append(f"USA: {ex}")
    try:
        uk(out, name_index(ca))
    except Exception as ex:  # noqa: BLE001
        errors.append(f"Storbritannia: {ex}")
    return out, errors


def uk_level(status: list) -> tuple[int, int]:
    """GOV.UK alert_status → (nivå 0–3, regionale råd 0/1)."""
    st = set(status or [])
    if "avoid_all_travel_to_whole_country" in st:
        lvl = 3
    elif "avoid_all_but_essential_travel_to_whole_country" in st:
        lvl = 2
    elif st & {"avoid_all_travel_to_parts", "avoid_all_but_essential_travel_to_parts"}:
        lvl = 1
    else:
        lvl = 0
    parts = 1 if st & {"avoid_all_travel_to_parts", "avoid_all_but_essential_travel_to_parts"} and lvl < 3 else 0
    return lvl, parts


def uk(out: dict, idx: dict) -> None:
    index = get_json(UK_INDEX)
    children = (index.get("links") or {}).get("children") or []
    print("GOV.UK: barn i indeksen:", len(children))
    if children:
        print("   eksempel:", json.dumps(children[0], ensure_ascii=False)[:700])
    slugs = []
    for ch in children:
        det = ch.get("details") or {}
        country = det.get("country") or {}
        slug = country.get("slug") or (ch.get("base_path") or "").rsplit("/", 1)[-1]
        name = country.get("name") or re.sub(r"\s+travel advice$", "", ch.get("title") or "", flags=re.I)
        if slug:
            slugs.append((slug, name, det.get("alert_status")))

    def page(item):
        slug, name, status = item
        if status is None:
            try:
                status = (get_json(UK_PAGE.format(slug)).get("details") or {}).get("alert_status") or []
            except Exception:  # noqa: BLE001
                return slug, name, None
        return slug, name, status

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(page, slugs))
    miss, fail = [], 0
    for slug, name, status in results:
        if status is None:
            fail += 1
            continue
        iso = idx.get(norm(name)) or idx.get(norm(slug.replace("-", " ")))
        if not iso:
            miss.append(name)
            continue
        lvl, parts = uk_level(status)
        e = out.setdefault(iso, {})
        if lvl >= e.get("uk", -1):
            e["uk"], e["ukr"], e["ks"] = lvl, parts, slug
    print("GOV.UK:", len(results), "sider,", fail, "feilet; uten treff:", ", ".join(miss[:30]))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--previous")
    a = ap.parse_args()
    with open(a.snapshot, encoding="utf-8") as f:
        snap = json.load(f)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    prev = None
    if a.previous and os.path.exists(a.previous):
        try:
            with open(a.previous, encoding="utf-8") as f:
                prev = json.load(f).get("travel")
        except Exception:  # noqa: BLE001
            prev = None
    if prev and prev.get("c"):
        try:
            age = now - dt.datetime.fromisoformat(prev["at"].replace("Z", "+00:00"))
            if age < dt.timedelta(hours=MAX_AGE_H):
                snap["travel"] = prev
                snap.setdefault("sources", {})["reiserad"] = {"ok": True, "ms": 0, "count": len(prev["c"]), "error": None}
                print("Reiseråd: gjenbruker forrige runde,", len(prev["c"]), "land")
                with open(a.snapshot, "w", encoding="utf-8") as f:
                    json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
                return 0
        except Exception:  # noqa: BLE001
            pass
    data, errors = fetch()
    if not data and prev:
        snap["travel"] = prev
        print("Reiseråd: henting feilet, beholder forrige:", errors)
    else:
        snap["travel"] = {"at": now.isoformat().replace("+00:00", "Z"), "c": data}
        avoid = sorted(k for k, v in data.items() if v.get("ca") == 3 or v.get("us") == 4 or v.get("uk") == 3)
        print("Reiseråd:", len(data), "land,", sum(1 for v in data.values() if "us" in v), "med USA-nivå,",
              sum(1 for v in data.values() if "uk" in v), "med britisk nivå;",
              "fraråder alle reiser:", " ".join(avoid), "| feil:", errors)
        for k in ("UA", "NO", "MX", "TH", "ES", "US", "IL", "CN"):
            print("  ", k, data.get(k))
    snap.setdefault("sources", {})["reiserad"] = {"ok": bool(data), "ms": 0, "count": len(data),
                                                  "error": "; ".join(errors) or None}
    with open(a.snapshot, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
