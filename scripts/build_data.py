#!/usr/bin/env python3
"""
Care Cost Explorer — data pipeline
==================================
Builds the JSON the website reads. Runs automatically via GitHub Actions;
you never need a terminal.

Three stages, each independently runnable:

  1. registry  — pull hospitals from CMS (name, address, type, star rating)
  2. geocode   — turn addresses into map coordinates (US Census, free)
  3. prices    — find and parse each hospital's federally required price file

Scope is controlled entirely by --region, so expanding from San Diego to
California to nationwide is a config change, not a rewrite.

  python scripts/build_data.py --region san-diego
  python scripts/build_data.py --region california
  python scripts/build_data.py --region us          # see SCALING NOTES below

DATA SOURCES (all public, no API keys, no authentication):
  CMS Hospital General Information ... data.cms.gov dataset xubh-q36u
      ~5,400 Medicare-registered hospitals: name, address, type, ownership,
      emergency services flag, CMS overall star rating.
  US Census Geocoder ................ geocoding.geo.census.gov
  Hospital price files .............. each hospital's own website, located via
      the /cms-hpt.txt convention that CMS has required since the CY2024 rule.

SCALING NOTES — read before running --region us:
  San Diego (~20 hospitals)  : minutes. Fine on free GitHub Actions.
  California (~400 hospitals): hours. Use --shard to split across parallel
                               jobs; the workflow does this automatically.
  Nationwide (~5,400)        : price files average 50MB-1GB EACH. A full
                               national refresh means downloading several
                               terabytes. This will NOT fit in free GitHub
                               Actions (6h job limit, limited storage).
                               Options at that scale: (a) run on a rented
                               server with real bandwidth, (b) refresh each
                               state on a rotating schedule rather than all
                               at once, or (c) license an already-parsed
                               dataset from an aggregator. Start with (b).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import struct
import sys
import time
import urllib.parse
import zipfile
import zlib
from pathlib import Path
from typing import Iterator, Optional

import requests
import http.client
import urllib3.exceptions as urllib3_exceptions

# Transport failures worth retrying rather than treating as a bad file.
# Ascension's CDN serves gzip + chunked with no content-length and
# intermittently breaks the connection mid-stream; a single attempt wrongly
# brands a readable file as unreadable (measured 11/12, vs 12/12 over 3 tries).
# urllib3's IncompleteRead/ProtocolError can surface either bare or wrapped by
# requests, so catch both layers.
_TRANSIENT_READ_ERRORS = (
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    urllib3_exceptions.IncompleteRead,
    urllib3_exceptions.ProtocolError,
    http.client.IncompleteRead,
)

# Low-coupling leaf data extracted to the ccx package (see ccx/__init__.py).
# Imported by name so build_data's runtime state and the smoke test's
# monkeypatch surface are unaffected. scripts/ is on sys.path in every entry
# point (script run, smoke_test, recover_local_files).
from ccx.config import (
    CMS_DATASET, CMS_API, CENSUS_GEOCODER, ROOT, DATA,
    REGIONS, US_STATES, KEEP_TYPES, TARGET_CODES,
)
from ccx.hints import DOMAIN_HINTS, KNOWN_MRF
from ccx.seeds import seed_domain, seed_url

UA = {"User-Agent": "care-cost-explorer (public CMS data; github.com/Altmatthc/care-cost-explorer)"}
# Some systems put their price-transparency page behind a WAF that refuses any
# non-browser user agent. Banner Health (Arizona's largest system, 31 hospitals
# in one manifest) answers the honest UA above with a Cloudflare 403 challenge
# page and a browser UA with the real file. CMS requires these files to be
# publicly accessible without barriers, so the block is a misconfiguration on
# their side rather than a request to stay out; we keep identifying ourselves
# first and only fall back when a fetch is actively refused.
BROWSER_UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/131.0.0.0 Safari/537.36")}


# Hospitals' file servers throttle or refuse repeated automated requests —
# Scripps began refusing connections after several runs. Retry with backoff
# rather than losing a hospital to a transient block.
SAS_RE = re.compile(r"[?&](?:sig|st|se)=")


def is_sas(url: str) -> bool:
    """True if the URL carries a shared SAS token (sig=/st=/se= params).

    Hospital price files are public; the tokens in their URLs expire and
    must never be committed to the repo. We keep only the base blob path
    and re-resolve a live signed link from the hospital's cms-hpt.txt at run
    time (see refresh_sas_url).
    """
    return bool(url) and bool(SAS_RE.search(url))


def base_url(url: str) -> str:
    """The URL with any query string (SAS token, tracking params) removed."""
    return (url or "").split("?")[0]


def _manifest_text(r) -> str:
    """Decode a cms-hpt.txt response with its real encoding.

    requests' r.text falls back to ISO-8859-1 when the server sends no charset,
    which mangles UTF-16 manifests (Sutter publishes UTF-16LE BOM) into NUL-byte
    garbage — the parser then silently finds zero locations. Detect the BOM
    first, then apparent_encoding, then latin-1.
    """
    raw = r.content
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw.decode("utf-8-sig", "replace")
    return raw.decode(r.apparent_encoding or "utf-8", "replace")


def _manifest_fetch(base: str, timeout: int):
    """GET a cms-hpt.txt, retrying once as a browser if a WAF refuses us.

    Centralised because two call sites fetch manifests (_manifest_urls and
    discover_mrf_candidates); fixing only one leaves half the pipeline blind
    to WAF-gated systems.
    """
    r = SESSION.get(f"{base}/cms-hpt.txt", headers=UA, timeout=timeout)
    if r.status_code in (401, 403, 405):
        # A WAF refusing the honest UA, not a missing file. Without this the
        # hospital is recorded as "no website could be determined": 16 Banner
        # hospitals went unharvested while their manifest served 31 files.
        r = SESSION.get(f"{base}/cms-hpt.txt", headers=BROWSER_UA, timeout=timeout)
    return r


def _manifest_urls(domain: str, timeout: int = 20) -> list[str]:
    """All mrf-url lines from a domain's cms-hpt.txt, signed URLs as published."""
    urls: list[str] = []
    for base in (f"https://{domain}", f"https://www.{domain}"):
        try:
            r = _manifest_fetch(base, timeout)
            if not r.ok:
                continue
            text = _manifest_text(r)
            if not text.strip():
                continue
            for line in text.splitlines():
                low = line.lower()
                # "mrf-url: https://..." form
                if "mrf-url" in low and ":" in line:
                    cand = line.split(":", 1)[1].strip()
                    if cand.startswith("http"):
                        urls.append(cand)
                # pipe-delimited form
                for part in line.split("|"):
                    part = part.strip()
                    if part.startswith("http") and re.search(r"\.(csv|json)", part, re.I):
                        urls.append(part)
            if urls:
                break
        except requests.RequestException:
            continue
    return urls


# Some hospital systems publish their cms-hpt.txt on a *state subdomain* rather
# than the corporate domain our registry carries (DOMAIN_HINTS maps "hca florida"
# -> hcahealthcare.com, whose /cms-hpt.txt is an EMPTY 200). The live signed
# manifest for HCA Florida lives at hcafloridahealthcare.com. When a hospital's
# stored mrf_url is a SAS/blob path, refresh_sas_url() must be pointed at the
# subdomain that actually publishes it — this map routes those lookups. Extend
# per state as other HCA (or similar) subdomains are discovered; the harvest
# loop falls back to the corporate domain if the override yields nothing.
MANIFEST_DOMAIN_OVERRIDES = {
    "hca florida": "hcafloridahealthcare.com",   # 27 FL hospitals, Azure blob
    # Corewell = post-merger parent of Spectrum Health + Beaumont (MI only).
    # The registry still carries spectrumhealth.org / beaumont.org, which both
    # return HTTP 403; corewellhealth.org serves a plain-text 21-location
    # manifest. Keys are matched against the hospital NAME by manifest_domain_for.
    #
    # A bare "beaumont" is NOT safe: Beaumont is also a Texas CITY, so it
    # claimed "Baptist Beaumont Hospital" (Beaumont, TX) and "William Beaumont
    # Amg (Ft Bliss)" (El Paso). "beaumont hospital" still matches the Texas
    # one by substring, so the Beaumont campuses are enumerated explicitly.
    "corewell health": "corewellhealth.org",
    "beaumont hospital - dearborn": "corewellhealth.org",
    "beaumont hospital - farmington hills": "corewellhealth.org",
    "beaumont hospital - grosse pointe": "corewellhealth.org",
    "beaumont hospital - taylor": "corewellhealth.org",
    "beaumont hospital royal oak": "corewellhealth.org",
    "beaumont hospital, troy": "corewellhealth.org",
    "spectrum health": "corewellhealth.org",
    "lakeland hospital": "corewellhealth.org",   # Lakeland St Joseph/Niles
    # Ascension publishes a 93-location manifest at the healthcare. subdomain;
    # the bare ascension.org 404s, yet the registry carries it for IN (13) and
    # FL (2). The manifest covers in/wi/tx/tn/fl/il/ks/ok/md and has NO mi
    # files, so Michigan's Ascension hospitals are genuinely absent from it —
    # they are NOT force-mapped here.
    "ascension": "healthcare.ascension.org",
    # MercyOne (Trinity Health). 9 of 10 verified Iowa hospitals already carry
    # mercyone.org in the registry; "Mercy Medical Center-New Hampton" carries
    # NO domain, so its manifest lookup resolved to None and discovery never
    # ran. Keyed on the full hospital name — a bare "mercy" would claim
    # unrelated Mercy hospitals in other states.
    "mercy medical center-new hampton": "mercyone.org",
}


def manifest_domain_for(h: dict) -> Optional[str]:
    """
    Domain to fetch cms-hpt.txt from when refreshing a stored SAS/blob link.

    Prefers an explicit per-system override (state subdomain), then the registry
    domain, then the URL's own host as a last resort. Returns None if nothing is
    known; callers treat that as "no manifest" and re-discover.
    """
    name = _flatten(h.get("name", ""))
    for pattern, dom in sorted(MANIFEST_DOMAIN_OVERRIDES.items(),
                               key=lambda x: len(x[0]), reverse=True):
        if _flatten(pattern) in name:
            return dom
    return h.get("domain")


def refresh_sas_url(url: str, domain: Optional[str] = None,
                    timeout: int = 20) -> tuple[Optional[str], bool]:
    """Replace a stale SAS URL with the current signed link for the same blob.

    The blob path (container/filename) is stable across re-signings; only the
    query string rotates — and HCA also rotates storage accounts, so the host can
    change between runs. Resolves from the hospital's cms-hpt.txt, which always
    carries the current token + host.

    Returns (live_url_or_None, host_changed). host_changed is True when the live
    link lives on a different blob host than the stored one (account rotation);
    callers should persist the new URL so future runs start from the right host.
    """
    base = url.split("?")[0]
    old_host = urllib.parse.urlparse(base).netloc
    blob = base.rsplit("/", 1)[-1]
    if domain is None:
        try:
            domain = old_host or urllib.parse.urlparse(base).netloc
        except Exception:
            return (None, False)
    for cand in _manifest_urls(domain, timeout=timeout):
        if cand.split("?")[0].rsplit("/", 1)[-1] == blob:
            new_host = urllib.parse.urlparse(cand.split("?")[0]).netloc
            return (cand, new_host != old_host)
    return (None, False)


def _make_session() -> requests.Session:
    s = requests.Session()
    try:
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        retry = Retry(
            total=4, connect=4, read=3, backoff_factor=3,
            status_forcelist=[408, 429, 500, 502, 503, 504],
            allowed_methods=["GET"], raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_maxsize=4)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
    except Exception:
        pass
    s.headers.update(UA)
    return s


SESSION = _make_session()


def guess_domains(name: str, city: str = "") -> list[str]:
    """
    Guess plausible domains from a hospital's name.

    Most hospitals aren't in the map above and never will be — there are 5,400
    of them. But hospital domains are highly predictable ("Enloe Medical
    Center" -> enloe.org), and guessing is safe here: a wrong guess produces a
    failed lookup, never wrong data, because every file found is verified to
    name the hospital before it's used.
    """
    n = _flatten(name)
    stop = {"the", "of", "at", "and", "inc", "llc", "hospital", "hospitals",
            "medical", "center", "centre", "health", "healthcare", "regional",
            "community", "memorial", "campus", "district", "care", "system",
            "general", "county", "city", "saint", "st"}
    words = [w for w in n.split() if w not in stop and len(w) > 2]
    if not words:
        words = [w for w in n.split() if len(w) > 2]
    if not words:
        return []

    # Ordered by likelihood, because each miss costs a lookup. Chain
    # hospitals usually use their full name (riversidecommunityhospital.com);
    # independents usually use a short distinctive stem (enloe.org). Try the
    # more specific forms first — a short stem like "good" or "riverside" is
    # rarely the hospital and often somebody else entirely.
    stems: list[str] = []
    full = "".join(w for w in _flatten(name).split() if w.isalnum())
    if 8 <= len(full) <= 34:
        stems.append(full)
    if len(words) >= 3:
        stems.append("".join(words[:3]))
    if len(words) >= 2:
        stems.append("".join(words[:2]))
    if city:
        c = "".join(_flatten(city).split())
        if words and 4 <= len(c) <= 18:
            stems.append(f"{words[0]}{c}")
    stems.append(words[0])

    out = []
    for s in dict.fromkeys(stems):
        if len(s) < 4:
            continue
        for suffix in (".com", ".org", "health.org", "healthcare.org"):
            cand = f"{s}{suffix}"
            if cand not in out:
                out.append(cand)
    return out[:10]


def _flatten(s: str) -> str:
    """Lowercase and strip punctuation so naming variants compare equal."""
    return re.sub(r"[^a-z0-9 ]", " ", str(s or "").lower())


def resolve_source(name: str) -> tuple[Optional[str], Optional[str]]:
    """
    Given a CMS facility name, return (known_mrf_url, domain).
    Longest pattern wins so 'scripps mercy hospital san diego' beats 'scripps'.
    """
    n = " ".join(_flatten(name).split())

    mrf = None
    for pattern in sorted(KNOWN_MRF, key=len, reverse=True):
        if " ".join(_flatten(pattern).split()) in n:
            mrf = KNOWN_MRF[pattern]
            break

    domain = None
    for pattern, dom in sorted(DOMAIN_HINTS, key=lambda x: len(x[0]), reverse=True):
        if " ".join(_flatten(pattern).split()) in n:
            domain = dom
            break

    return mrf, domain


# ===========================================================================
# STAGE 1 — REGISTRY
# ===========================================================================
def proper_case(s: str) -> str:
    """
    Title-case a CMS all-caps name without the str.title() possessive bug
    ("St Joseph'S" -> "St Joseph's"), and keep common initialisms upright.
    """
    out = s.title()
    out = re.sub(r"(\w)'S\b", r"\1's", out)
    for word in ("UCSF", "UCLA", "UCSD", "UC", "USC", "HCA", "CHI", "UT", "UTMB", "UMC", "VA", "LLC", "LP", "II", "III"):
        out = re.sub(rf"\b{word.title()}\b", word, out)
    return out


def field(row: dict, *names) -> str:
    """
    CMS field names vary between dataset versions and casing conventions
    ("Facility Name", "facility_name", "County/Parish", "county_parish").
    Normalize punctuation away so a lookup works against any of them.
    """
    def norm(s):
        return re.sub(r"[^a-z0-9]", "", str(s).lower())

    lowered = {norm(k): v for k, v in row.items()}
    for n in names:
        v = lowered.get(norm(n))
        if v not in (None, ""):
            return str(v)
    return ""


def fetch_all_rows(debug: bool = False) -> list[dict]:
    """
    Fetch the whole Hospital General Information dataset as the bulk CSV and
    filter locally.

    We used to page the datastore *query* API (…/datastore/query/<id>/0?limit&
    offset). That API became unreliable in Oct 2026: it rate-limits with 403s
    and rejects deep pages with 400 past ~offset 4000, which killed the registry
    step for every state. The bulk CSV is one request, no paging, no offset
    ceiling, and is the same source build_quality.py already uses successfully.
    Cached 7 days under data/registry-cache/ so a statewide run hits CMS once.

    Returns rows with the CSV's own header keys ("Facility ID", "City/Town",
    …); field() normalizes punctuation so every existing lookup still resolves.
    """
    cache_dir = DATA / "registry-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    csv_path = cache_dir / "hospital_general_information.csv"
    fresh = csv_path.exists() and (time.time() - csv_path.stat().st_mtime) < 7 * 86400

    if not fresh:
        meta_url = (f"https://data.cms.gov/provider-data/api/1/metastore/"
                    f"schemas/dataset/items/{CMS_DATASET}")
        meta = SESSION.get(meta_url, headers=UA, timeout=60)
        meta.raise_for_status()
        url = meta.json()["distribution"][0]["downloadURL"]
        resp = SESSION.get(url, headers=UA, timeout=180)
        resp.raise_for_status()
        csv_path.write_bytes(resp.content)
        if debug:
            print(f"  downloaded registry CSV ({len(resp.content)//1024} KB) from {url}")

    text = csv_path.read_text(encoding="utf-8-sig", errors="replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        print("  !! registry CSV parsed to zero rows.", file=sys.stderr)
        return []
    print(f"  registry CSV OK ({len(rows)} rows). Fields: {sorted(rows[0].keys())[:8]}…")
    if debug:
        print(f"  Sample row: {json.dumps(rows[0], indent=2)[:1200]}")
    return rows


def fetch_registry(region: str, debug: bool = False,
                   type_filter: bool = True) -> list[dict]:
    """Pull hospitals for a region from the CMS Provider Data Catalog."""
    cfg = REGIONS[region]
    rows = fetch_all_rows(debug=debug)
    print(f"  fetched {len(rows)} total rows from CMS")
    if not rows:
        return []

    # --- filter by state ---
    if cfg["state"]:
        before = len(rows)
        rows = [r for r in rows
                if field(r, "state", "state_code", "provider_state").upper() == cfg["state"]]
        print(f"  state == {cfg['state']}: {before} -> {len(rows)}")
        if not rows:
            sample = {field(r, "state", "state_code") for r in fetch_all_rows()[:50]}
            print(f"  !! No rows matched. Sample state values seen: {sample}", file=sys.stderr)
            return []

    # --- filter by county ---
    if cfg["counties"]:
        wanted = {c.upper().replace(" COUNTY", "").strip() for c in cfg["counties"]}
        before = len(rows)
        kept = []
        seen = set()
        for r in rows:
            county = field(r, "county_parish", "county_name", "county",
                           "countyparish").upper().replace(" COUNTY", "").strip()
            seen.add(county)
            if county in wanted:
                kept.append(r)
        print(f"  county in {sorted(wanted)}: {before} -> {len(kept)}")
        if not kept:
            print(f"  !! No county match. Values seen in {cfg['state']}: "
                  f"{sorted(c for c in seen if c)[:25]}", file=sys.stderr)
            return []
        rows = kept

    # --- filter by hospital type ---
    if type_filter:
        before = len(rows)
        kept, seen = [], set()
        for r in rows:
            htype = field(r, "hospital_type", "type", "facility_type")
            seen.add(htype)
            # substring match, so "Acute Care Hospitals" and
            # "Acute Care - Veterans Administration" both pass
            if any(k.lower() in htype.lower() or htype.lower() in k.lower()
                   for k in KEEP_TYPES if htype):
                kept.append(r)
        print(f"  hospital type filter: {before} -> {len(kept)}")
        if not kept:
            print(f"  !! No type match. Values seen: {sorted(t for t in seen if t)}",
                  file=sys.stderr)
            print("  !! Re-run with --no-type-filter to keep everything.", file=sys.stderr)
            return []
        rows = kept

    # --- shape into our records ---
    hospitals = []
    for r in rows:
        ccn = field(r, "facility_id", "provider_id", "ccn", "federal_provider_number")
        stars_raw = field(r, "hospital_overall_rating", "overall_rating")
        fac_name = field(r, "facility_name", "provider_name", "name")
        known_mrf, domain = resolve_source(fac_name)
        # Community seed list (data/mrf-seeds.csv): the hospital's own site
        # domain, used only when no hand-written hint matched. Discovery and
        # the identity check still gate anything found there.
        if not domain and not known_mrf:
            domain = seed_domain(ccn)
        hospitals.append({
            "id": f"ccn-{ccn}" if ccn else f"x-{len(hospitals)}",
            "ccn": ccn,
            "name": proper_case(field(r, "facility_name", "provider_name", "name")),
            "system": proper_case(field(r, "hospital_ownership", "ownership")),
            "ownership": field(r, "hospital_ownership", "ownership"),
            "city": field(r, "citytown", "city", "city_town").title(),
            "state": field(r, "state", "state_code"),
            "county": field(r, "county_parish", "county_name", "county").title(),
            "address": field(r, "address", "address_line_1", "street_address").title(),
            "zip": field(r, "zip_code", "zip", "postal_code"),
            "phone": field(r, "telephone_number", "phone_number", "phone"),
            "type": field(r, "hospital_type", "type"),
            "stars": int(stars_raw) if stars_raw.isdigit() else None,
            "hasER": field(r, "emergency_services", "has_emergency_services").lower().startswith("y"),
            "domain": domain,
            "verified_source": bool(known_mrf),
            "lat": None, "lng": None, "mrf_url": known_mrf,
        })
    with_src = sum(1 for h in hospitals if h["mrf_url"] or h["domain"])
    print(f"  -> {len(hospitals)} hospitals in {cfg['label']}")
    print(f"     {with_src} have a known price-file source, "
          f"{len(hospitals) - with_src} need one added to DOMAIN_HINTS")
    for h in hospitals:
        if not (h["mrf_url"] or h["domain"]):
            print(f"       ? {h['name']}")
    return hospitals


# ===========================================================================
# STAGE 2 — GEOCODE
# ===========================================================================
def geocode(h: dict) -> bool:
    """
    Resolve one hospital address to coordinates.

    The Census geocoder is authoritative but fails on some addresses — a suite
    number, a campus name, a PO box. A hospital that fails geocoding vanishes
    from the map entirely even when we have its prices, which is a worse
    outcome than a slightly imprecise pin. So: exact address first, then the
    address without its second line, then the ZIP centroid.
    """
    attempts = [
        f"{h['address']}, {h['city']}, {h['state']} {h['zip']}",
        # Drop anything after a comma or "suite"/"bldg" in the street line.
        f"{re.split(r',| suite | ste | bldg | building ', h['address'], flags=re.I)[0]}, "
        f"{h['city']}, {h['state']} {h['zip']}",
        f"{h['city']}, {h['state']} {h['zip']}",
    ]
    for i, addr in enumerate(attempts):
        if _geocode_once(h, addr):
            if i:
                print(f"    (matched {h['name']} on a simplified address)")
            return True
    # Last resort: the ZIP centroid. Good to about a mile, which is fine for
    # ranking by distance and far better than being unmappable.
    if h.get("zip") and _zip_centroid(h):
        print(f"    (fell back to ZIP centroid for {h['name']})")
        return True
    return False


_ZIP_CACHE: dict = {}


def _zip_centroid(h: dict) -> bool:
    z = str(h.get("zip", "")).strip()[:5]
    if not z:
        return False
    if z in _ZIP_CACHE:
        h["lat"], h["lng"] = _ZIP_CACHE[z]
        h["geo_approx"] = True
        return True
    try:
        r = SESSION.get(f"https://api.zippopotam.us/us/{z}", timeout=20)
        if r.ok:
            p = r.json()["places"][0]
            h["lat"] = round(float(p["latitude"]), 5)
            h["lng"] = round(float(p["longitude"]), 5)
            h["geo_approx"] = True
            _ZIP_CACHE[z] = (h["lat"], h["lng"])
            return True
    except Exception:
        pass
    return False


def _geocode_once(h: dict, addr: str) -> bool:
    try:
        r = SESSION.get(CENSUS_GEOCODER, params={
            "address": addr, "benchmark": "Public_AR_Current", "format": "json",
        }, headers=UA, timeout=30)
        r.raise_for_status()
        matches = r.json().get("result", {}).get("addressMatches", [])
        if matches:
            c = matches[0]["coordinates"]
            h["lat"], h["lng"] = round(c["y"], 5), round(c["x"], 5)
            h["geo_approx"] = False
            return True
    except Exception:
        pass
    return False


# ===========================================================================
# STAGE 3 — PRICE FILES
# ===========================================================================
SOURCE_PAGES: dict[str, str] = {}     # domain -> hospital's price page


def discover_mrf_candidates(domain: str, timeout: int = 20) -> list[str]:
    """
    Collect EVERY price-file URL a system publishes in its /cms-hpt.txt.

    A multi-hospital system lists one file per facility. Previously we took
    whichever appeared first, which is how San Diego Kaiser ended up reading a
    Northern California file. Returning all of them lets the caller verify
    each and choose the one that actually belongs to the hospital.
    """
    urls: list[str] = []
    for base in (f"https://{domain}", f"https://www.{domain}"):
        try:
            r = _manifest_fetch(base, timeout)
            if not r.ok:
                continue
            text = _manifest_text(r)
            if not text.strip():
                continue
            for line in text.splitlines():
                low = line.lower()
                # The spec also carries the human-facing price page.
                if "source-page-url" in low and ":" in line:
                    page = line.split(":", 1)[1].strip()
                    if page.startswith("http"):
                        SOURCE_PAGES.setdefault(domain, page)
                # "mrf-url: https://..." form
                if "mrf-url" in low and ":" in line:
                    cand = line.split(":", 1)[1].strip()
                    if cand.startswith("http"):
                        urls.append(cand)
                # pipe-delimited form
                for part in line.split("|"):
                    part = part.strip()
                    if part.startswith("http") and re.search(r"\.(csv|json)", part, re.I):
                        urls.append(part)
            if urls:
                break
        except requests.RequestException:
            continue
    # de-duplicate, preserving order
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def discover_mrf(domain: str) -> Optional[str]:
    """Backwards-compatible single-result helper."""
    c = discover_mrf_candidates(domain)
    return c[0] if c else None


def pick_matching_file(hospital_name: str, domain: str,
                       verbose: bool = True,
                       expected_address: str = "") -> Optional[str]:
    """
    From everything a system publishes, return the file that identifies itself
    as this hospital. Returns None rather than guessing.
    """
    cands = discover_mrf_candidates(domain)
    if not cands:
        return None
    if verbose:
        print(f"      {len(cands)} file(s) published by {domain}")

    # Rank by how well the FILENAME resembles the hospital, best first. A
    # boolean sort left large systems in alphabetical order — Kaiser publishes
    # 41 files and the San Diego one sorted past the cutoff behind a run of
    # Northern California files.
    scored = sorted(
        ((match_score(hospital_name, u.split("/")[-1]), u) for u in cands),
        key=lambda t: -t[0])
    if verbose and scored:
        top = ", ".join(f"{s:.2f} {u.split('/')[-1][:44]}" for s, u in scored[:3])
        print(f"      best filename matches: {top}")

    # Check every candidate with any token overlap, then fall back to the rest.
    plausible = [u for s, u in scored if s > 0]
    remainder = [u for s, u in scored if s == 0]
    passing: list[tuple[float, str, str]] = []
    for url in (plausible + remainder)[:25]:
        ident = read_identity(url)
        names = [n for n in (ident["hospital_name"], ident["location_name"],
                             url.split("/")[-1]) if n]
        best_name = max((match_score(hospital_name, n) for n in names), default=0.0)
        if best_name < 0.6:
            continue
        addr = address_score(expected_address, ident.get("address", "")) \
            if expected_address else 0.0
        label = names[0][:60] if names else url.split("/")[-1][:60]
        passing.append((best_name + addr, url, f"{label} (name {best_name:.2f}"
                        + (f", address {addr:.2f}" if expected_address else "") + ")"))
        # A perfect name match with no competing candidate needs no tiebreak.
        if best_name >= 0.99 and not expected_address:
            break

    if passing:
        passing.sort(key=lambda t: -t[0])
        if verbose and len(passing) > 1:
            print(f"      {len(passing)} candidate(s) matched; "
                  f"choosing best by name + address:")
            for s, u, why in passing[:4]:
                print(f"        {s:.2f}  {why}")
        best = passing[0]
        if verbose:
            print(f"      selected {best[1].split('/')[-1][:70]} ({best[2]})")
        return best[1]
    if verbose:
        print(f"      none of {len(cands)} published files identify as "
              f"'{hospital_name}'. What was published:")
        for url in [u for _, u in scored[:8]]:
            ident = read_identity(url)
            label = ident.get("hospital_name") or ident.get("location_name") or "?"
            print(f"        {url.split('/')[-1][:66]}")
            print(f"           identifies as: {label[:70]}")
        if len(cands) > 8:
            print(f"        ... and {len(cands)-8} more")
    return None


# A real code column is "code"/"code|1"/"code_1", or a named standard-code
# column such as "hcpcs/cpt code", "cpt", "ms-drg", "apc", "billing code".
# Matching loosely on the substring "code" previously caught a hospital's legal
# attestation paragraph (which contains "encoded"), so every alternative is
# anchored and bounded — short header cells only (looks_like_header drops cells
# >= 80 chars), never free prose.
CODE_COL_RE = re.compile(
    r"^(?:"
    r"code\s*[|_]?\s*\d*"                        # code, code|1, code_2
    r"|(?:hcpcs|cpt)(?:[\s/]*(?:hcpcs|cpt))?(?:\s*code)?"   # hcpcs, cpt, hcpcs/cpt code
    r"|(?:ms[\s-]*)?drg(?:\s*code)?"             # drg, ms-drg, ms drg code
    r"|apc(?:\s*code)?"                          # apc
    r"|(?:billing|procedure|charge)\s*code"      # billing/procedure/charge code
    r"|code[\s_]*(?:type|1|2)?\s*[|_]?\s*\d*"
    r")$")
CHARGE_HINTS = ("standard_charge", "gross_charge", "discounted_cash",
                "cash_price", "negotiated", "payer_name")


def looks_like_header(cells: list[str]) -> bool:
    """
    CMS v2/v3 files begin with two metadata rows before the real header.
    Identify the header by requiring a genuine code column, plus either a
    description column or a recognizable charge column. Long prose cells are
    ignored so attestation text can't masquerade as a header.
    """
    cl = [c.strip().lower() for c in cells if len(c.strip()) < 80]
    if not cl:
        return False
    has_code = any(CODE_COL_RE.match(c) for c in cl)
    has_desc = any(c == "description" for c in cl)
    has_charge = any(any(h in c for h in CHARGE_HINTS) for c in cl)
    return has_code and (has_desc or has_charge)


def rows_from_lines(lines: Iterator[str]) -> Iterator[dict]:
    """Turn decoded CSV text lines into row dicts, detecting the header row."""
    header = None
    preamble = []
    for row in csv.reader(lines):
        if header is None:
            if looks_like_header(row):
                header = [c.strip().lower() for c in row]
            else:
                preamble.append(row)
                if len(preamble) > 25:
                    widest = max(preamble, key=len)
                    if len(widest) > 3:
                        header = [c.strip().lower() for c in widest]
                        print(f"      (header not identified; falling back "
                              f"to widest row, {len(header)} columns)")
                    else:
                        return
            continue
        yield dict(zip(header, row))


def stream_rows(url: str) -> Iterator[dict]:
    """
    Stream a CSV price file without loading it into memory. These run
    30MB-1GB; loading one whole would kill the job.
    """
    with SESSION.get(url, stream=True, headers=UA, timeout=300) as resp:
        resp.raise_for_status()
        lines = (l.decode("utf-8", "replace") for l in resp.iter_lines() if l)
        yield from rows_from_lines(lines)


def stream_zip_rows(url: str) -> Iterator[dict]:
    """
    Download a zipped CSV price file and stream its rows. Baptist Health,
    BayCare and UF Health all publish their MRF as a single CSV inside a zip
    archive — sometimes from a URL with no ".zip" extension at all. Unlike
    stream_rows, this can't avoid loading the archive into memory: zipfile
    needs the whole byte stream to read the central directory at the end.
    """
    with SESSION.get(url, headers=UA, timeout=300) as resp:
        resp.raise_for_status()
        zf = zipfile.ZipFile(io.BytesIO(resp.content))
        name = next((n for n in zf.namelist()
                     if n.lower().endswith((".csv", ".txt"))), None)
        if not name:
            return
        lines = zf.read(name).decode("utf-8", "replace").splitlines()
    yield from rows_from_lines(iter(lines))


def sniff_content_kind(url: str) -> str:
    """
    Determine a price file's real format from its bytes rather than trusting
    its URL. UF Health serves a zip from a URL with no extension, and
    AdventHealth serves JSON from a "download.aspx" URL — both would
    otherwise be fed to the CSV parser as garbage text.
    """
    with SESSION.get(url, stream=True, headers=UA, timeout=60) as resp:
        resp.raise_for_status()
        head = next(resp.iter_content(16), b"")
    if head[:4] == b"PK\x03\x04":
        return "zip"
    stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped[:1] in (b"{", b"["):
        return "json"
    return "csv"


# ---------------------------------------------------------------------------
# FILE IDENTITY VERIFICATION
# cms-hpt.txt discovery returns whichever file a system happens to list first.
# For a multi-hospital system that file may belong to an entirely different
# facility — in testing, San Diego Kaiser hospitals resolved to a Northern
# California file. Verify the file names the hospital we asked for; if it
# clearly doesn't, refuse it. No data is better than another hospital's data.
# ---------------------------------------------------------------------------
# Only words that carry no distinguishing power. "Memorial", "Community" and
# similar are deliberately NOT here: they are exactly what separates
# "Sharp Memorial" from "Sharp Chula Vista".
GENERIC_TOKENS = {
    "hospital", "medical", "center", "centre", "health", "healthcare", "hlthcr",
    "the", "of", "and", "for", "inc", "llc", "system", "campus", "care",
    "ctr", "med", "svcs", "hosp",
}

# 'joseph' vs 'josephs' / 'douglass' vs 'douglas': the CMS name and the file's
# name differ only by a possessive or plural 's'. _flatten keeps apostrophes
# out but each side tokenizes differently ('joseph' from "Joseph's", 'josephs'
# from the filename 'st-josephs-...'). Fold trailing 's' on both sides when
# rescuing a zero/low overlap — never on short tokens, so 'bus' vs 'bush'
# style collisions can't fuse campuses.
def _fold_s(t: str) -> str:
    return t[:-1] if len(t) > 4 and t.endswith("s") else t


# Filenames carry boilerplate that dilutes the real name: an EIN, the words
# "standard charges", a region code, a language code, the extension. Kaiser's
# "941105628-san-diego-clairemont-medical-center-standard-charges-scal-en.csv"
# scored 0.50 purely because of this padding.
FILE_NOISE = {
    "standard", "charges", "standardcharges", "chargemaster", "csv", "json",
    "xlsx", "scal", "ncal", "nw", "co", "mas", "hi", "ga", "en", "es",
    "shoppable", "services", "price", "prices", "pricing", "transparency",
    "machine", "readable", "file", "cdm", "list", "final", "current",
}


def name_tokens(s: str) -> set[str]:
    # split glued CamelCase runs: 'AdventHealthGordon' -> 'Advent Health Gordon'
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(s or ""))
    toks = {t for t in _flatten(spaced).split()
            if len(t) > 2 and not t.isdigit()}
    distinctive = toks - GENERIC_TOKENS - FILE_NOISE
    distinctive = _expand_glued(distinctive) or distinctive
    return distinctive or (toks - FILE_NOISE) or toks


# System brand words. Not facility-distinguishing (every AdventHealth campus
# shares "advent"), and spelled differently across CMS vs filename
# ("Adventhealth" one-word vs "AdventHealthGordon" glued), so the tokenizers
# produce different brand tokens. match_score discounts them when a
# distinctive token already matches. Keep this list to unambiguous parent
# brands; adding a distinctive word here would wrongly fuse campuses.
BRAND_TOKENS = {
    "advent", "adventhealth", "advhealth",
    "piedmont", "wellstar", "wellness", "northside", "scripps", "sharp",
    "dignity", "hca", "methodist", "baylor", "covenant", "christus",
    "ascension", "seton", "providence", "kaiser", "sutter", "banner",
    "novant", "atrium", "vidant", "carle", "geisinger", "montefiore",
    "hackensack", "meridian", "promedica", "bronson", "trinity",
}

# Filename abbreviations that are initials of one specific CMS facility name.
# Only add an entry when the expansion is unambiguous: PSMC expands to
# 'phoebe sumter medical center' and still cross-scores 0.50 (below threshold)
# against the OTHER Phoebe facilities, so sibling mix-ups stay rejected.
NAME_ABBREVIATIONS = {
    "psmc": "phoebe sumter medical center",
    "pwmc": "phoebe worth medical center",
}


def _expand_glued(toks: set[str]) -> set[str]:
    out = set(toks)
    for t in toks:
        if t in NAME_ABBREVIATIONS:
            out |= {w for w in _flatten(NAME_ABBREVIATIONS[t]).split() if len(w) > 2}
    return out


def match_score(expected: str, actual: str) -> float:
    """
    Similarity between a CMS facility name and a candidate file's name.
    Returns 0..1. Used both to rank candidates and to accept or reject them.
    """
    a, b = name_tokens(expected), name_tokens(actual)
    if not a or not b:
        return 1.0
    shared = a & b
    if not shared:
        folded = {_fold_s(t) for t in a} & {_fold_s(t) for t in b}
        if not folded:
            return 0.0
        # possessive/plural variant: 'joseph' == 'josephs'. fold both sides and
        # score the folded sets so the variants count as evidence, not dilution
        a = {_fold_s(t) for t in a}
        b = {_fold_s(t) for t in b}
        shared = a & b
    # A system brand ("adventhealth", or its CamelCase-glued form "advent") is
    # spelled differently in the CMS name vs the filename, so one side carries
    # an *unmatched* brand token that only dilutes the score. Remove brand
    # tokens that are NOT shared (never a shared token, which is real evidence)
    # before scoring. Guarded so a name that is brand-only keeps its tokens.
    # Distinctive tokens are never in BRAND_TOKENS, so sibling campuses
    # (Sharp Memorial vs Sharp Chula Vista share no distinctive token) still
    # return 0.0 above and are never fused.
    unshared_brand = {t for t in ((a | b) - shared) if t in BRAND_TOKENS}
    if unshared_brand and (shared - unshared_brand):
        a = (a - unshared_brand) or a
        b = (b - unshared_brand) or b
    # possessive/plural near-miss on an otherwise-matching pair:
    # 'joseph' vs 'josephs' keeps overlap at 1/2 when it should be 2/2.
    # Count folded variants as shared evidence (still scored over full
    # denominators, so extra words on either side keep diluting).
    folded_shared = {_fold_s(t) for t in a} & {_fold_s(t) for t in b}
    if len(folded_shared) > len(shared):
        shared = folded_shared
    return max(len(shared) / len(a), len(shared) / len(b))


def names_match(expected: str, actual: str, threshold: float = 0.6) -> bool:
    """
    Compare a CMS facility name against the name inside a price file.
    Compares distinctive tokens only, so "Scripps Mercy Hospital" still
    matches "Scripps Mercy Hospital San Diego", while "Sharp Memorial"
    does not match "Sharp Chula Vista".
    """
    a, b = name_tokens(expected), name_tokens(actual)
    if not a or not b:
        return True          # nothing to compare on; don't block
    # Compare in both directions. A system may name its file more briefly than
    # CMS names the facility ("San Diego Medical Center" vs "Kaiser Foundation
    # Hospital - San Diego"), which a one-directional check would reject.
    return match_score(expected, actual) >= threshold


def _fill_csv_identity(ident: dict, rows: list) -> None:
    """Populate ident fields from parsed CSV rows (header row + first data row)."""
    if len(rows) >= 2:
        hdr = [c.strip().lower() for c in rows[0]]
        vals = rows[1]
        rec = dict(zip(hdr, vals))
        ident["hospital_name"] = rec.get("hospital_name", "")
        ident["location_name"] = rec.get("location_name", "") or rec.get("hospital_location", "")
        ident["address"] = rec.get("hospital_address", "")
        # Freshness and schema version are published in every file's header
        # and nobody aggregates them. A file last updated two years ago is
        # a compliance signal in itself.
        ident["last_updated"] = rec.get("last_updated_on", "")
        ident["version"] = rec.get("version", "")
        ident["raw"] = " | ".join(vals[:5])


def read_identity(url: str) -> dict:
    """Read a price file's metadata header without downloading the whole file.

    Retries transient transport failures. Some hosts (Ascension's CDN) serve
    gzip + chunked with no content-length and intermittently break the
    connection mid-stream, which surfaces as ChunkedEncodingError /
    IncompleteRead. Measured: a single attempt succeeded on 11 of 12 files,
    while 3 attempts succeeded on 12 of 12 — the failure is intermittent, not
    a property of the file, so one attempt wrongly brands a good file as
    unreadable and verify_file_belongs then refuses it.

    An EMPTY identity is NOT the same as a mismatched one: callers treat a
    blank dict as "could not read", so returning one after a transient error
    silently converts a recoverable fetch into a permanent no_file.
    """
    ident = {"hospital_name": "", "location_name": "", "address": "",
             "last_updated": "", "version": "", "raw": ""}
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            return _read_identity_once(url, dict(ident))
        except _TRANSIENT_READ_ERRORS as e:
            if attempt == attempts:
                print(f"      identity check failed after {attempts} attempts: {e}")
                return ident
            print(f"      identity read truncated ({type(e).__name__}), "
                  f"retry {attempt + 1}/{attempts}")
            time.sleep(2 * attempt)
        except Exception as e:
            # Genuine parse/HTTP problem — retrying would not help.
            print(f"      identity check failed: {e}")
            return ident
    return ident


def _identity_from_zip_head(head: bytes, chunk_iter, ident: dict):
    """Parse a zip's LOCAL file header to read identity without the whole file.

    A zip's central directory lives at the END, so zipfile needs every byte —
    fatal for a 194 MB price file fetched only to read four header rows. But
    the local file header at offset 0 already names the member and is followed
    immediately by its raw deflate stream, so inflating the first chunk gives
    the CSV header.

    Returns the filled ident on success, or None to let the caller fall back
    to the whole-file path (stored/encrypted members, unexpected layouts).
    """
    LFH = 30  # fixed-size local file header
    try:
        if len(head) < LFH:
            head += next(chunk_iter, b"")
        if len(head) < LFH:
            return None
        (_sig, _ver, flag, method, _t, _d,
         _crc, _csize, _usize, nlen, elen) = struct.unpack("<IHHHHHIIIHH", head[:LFH])
        if flag & 0x1:                      # encrypted
            return None
        # Pull enough bytes to cover the variable-length name/extra fields
        # plus a useful slice of compressed data.
        need = LFH + nlen + elen + 262144
        while len(head) < need:
            chunk = next(chunk_iter, b"")
            if not chunk:
                break
            head += chunk
        name = head[LFH:LFH + nlen].decode("utf-8", "replace")
        if name and not name.lower().endswith((".csv", ".txt", ".json")):
            return None
        body = head[LFH + nlen + elen:]
        if not body:
            return None
        if method == 0:                     # stored
            raw = body
        elif method == 8:                   # deflate
            raw = zlib.decompressobj(-zlib.MAX_WBITS).decompress(body, 2_000_000)
        else:
            return None
        if not raw:
            return None
        if name.lower().endswith(".json"):
            text = raw.decode("utf-8", "replace")
            ident["raw"] = text[:400]
            m = re.search(r'"hospital_name"\s*:\s*"([^"]{2,120})"', text)
            if m:
                ident["hospital_name"] = m.group(1)
            m = re.search(r'"(?:location_name|hospital_location)"\s*:\s*\[?\s*"([^"]{2,120})"', text)
            if m:
                ident["location_name"] = m.group(1)
            return ident
        lines = raw.decode("utf-8", "replace").splitlines()[:4]
        _fill_csv_identity(ident, list(csv.reader(lines)))
        # Only trust it if something actually parsed; otherwise let the caller
        # retry the whole-file route rather than reporting a blank identity.
        if ident["hospital_name"] or ident["location_name"]:
            return ident
        return None
    except (struct.error, zlib.error, StopIteration, UnicodeDecodeError):
        return None


def _read_identity_once(url: str, ident: dict) -> dict:
    """One attempt at reading a price file's identity header."""
    with SESSION.get(url, stream=True, headers=UA, timeout=120) as r:
        r.raise_for_status()
        chunk_iter = r.iter_content(65536)
        head = next(chunk_iter, b"")

        if head[:4] == b"PK\x03\x04":
            # Zip. FL systems (Baptist Health) publish small ones; Ascension
            # publishes a 194 MB zip behind a .csv name and a text/csv
            # content-type. Joining the whole stream to reach the central
            # directory means downloading the ENTIRE file for an identity
            # check, which dies partway on anything large — and no amount of
            # retrying fixes a size problem.
            #
            # The local file header at the start carries everything needed:
            # member name, then the raw deflate stream. Inflating the first
            # chunk yields the CSV header rows without the central directory.
            # Measured on Ascension Indiana: full identity from 607 KB
            # instead of 194 MB.
            ident_from_head = _identity_from_zip_head(head, chunk_iter, ident)
            if ident_from_head is not None:
                return ident_from_head
            # Local-header read failed (stored/encrypted member, odd layout):
            # fall back to the whole-file path, which is correct for the small
            # zips it was written for.
            content = head + b"".join(chunk_iter)
            try:
                zf = zipfile.ZipFile(io.BytesIO(content))
                csv_name = next((n for n in zf.namelist() if n.lower().endswith(".csv")), None)
            except zipfile.BadZipFile:
                csv_name = None
            if csv_name:
                lines = zf.read(csv_name).decode("utf-8", "replace").splitlines()[:4]
                _fill_csv_identity(ident, list(csv.reader(lines)))
            return ident

        is_json = url.lower().split("?")[0].endswith(".json") or head.lstrip()[:1] == b"{"
        if is_json:
            data = head
            while len(data) < 60000:
                chunk = next(chunk_iter, b"")
                if not chunk:
                    break
                data += chunk
            text = data.decode("utf-8", "replace")
            ident["raw"] = text[:400]
            m = re.search(r'"hospital_name"\s*:\s*"([^"]{2,120})"', text)
            if m:
                ident["hospital_name"] = m.group(1)
            m = re.search(r'"(?:location_name|hospital_location)"\s*:\s*\[?\s*"([^"]{2,120})"', text)
            if m:
                ident["location_name"] = m.group(1)
            if not ident["hospital_name"] and not ident["location_name"]:
                # FL/CMS files nest everything under a top-level "data"
                # envelope ({"data": {...}}); look inside it before
                # giving up.
                dm = re.search(r'"data"\s*:\s*\{', text)
                if dm:
                    tail = text[dm.end():]
                    m = re.search(r'"hospital_name"\s*:\s*"([^"]{2,120})"', tail)
                    if m:
                        ident["hospital_name"] = m.group(1)
                    m = re.search(r'"(?:location_name|hospital_location)"\s*:\s*\[?\s*"([^"]{2,120})"', tail)
                    if m:
                        ident["location_name"] = m.group(1)
            return ident

        # Plain CSV: only need the header row and first data row.
        lines = head.decode("utf-8", "replace").splitlines()[:4]
        _fill_csv_identity(ident, list(csv.reader(lines)))
    return ident


def address_score(expected: str, actual: str) -> float:
    """
    Compare street addresses. Kaiser publishes both a Clairemont and a Zion
    file for San Diego and CMS lists one "Kaiser Foundation Hospital - San
    Diego", so the name alone can't decide. The street address can.
    """
    def parts(s):
        s = _flatten(s)
        nums = {t for t in s.split() if t.isdigit()}
        words = {t for t in s.split()
                 if len(t) > 2 and not t.isdigit()
                 and t not in {"road", "street", "avenue", "drive", "boulevard",
                               "lane", "way", "suite", "ste", "the"}}
        return nums, words

    en, ew = parts(expected)
    an, aw = parts(actual)
    if not (en or ew) or not (an or aw):
        return 0.0
    score = 0.0
    if en & an:
        score += 0.6                      # same street number is strong evidence
    if ew and aw:
        score += 0.4 * len(ew & aw) / len(ew)
    return min(score, 1.0)


def verify_file_belongs(hospital_name: str, url: str) -> tuple[bool, str]:
    """Return (ok, explanation) for whether this file belongs to this hospital."""
    ident = read_identity(url)
    candidates = [ident["hospital_name"], ident["location_name"], url.split("/")[-1]]
    candidates = [c for c in candidates if c]
    if not candidates:
        return True, "no identifying metadata; accepted"
    for c in candidates:
        if names_match(hospital_name, c):
            return True, f"matches '{c[:60]}'"
    return False, (f"file identifies as '{candidates[0][:60]}' "
                   f"which does not match '{hospital_name}'")


# ---------------------------------------------------------------------------
# JSON price files
# CMS publishes a JSON schema alongside the CSV templates. Structure:
#   { "hospital_name": ..., "standard_charge_information": [
#       { "description": ...,
#         "code_information": [ {"code": "70551", "type": "CPT"}, ... ],
#         "standard_charges": [
#           { "gross_charge": .., "discounted_cash": .., "minimum": .., "maximum": ..,
#             "payers_information": [
#               {"payer_name": .., "plan_name": .., "standard_charge_dollar": ..,
#                "estimated_amount": ..} ] } ] } ] }
# These files are as large as the CSVs, so they're streamed with ijson rather
# than loaded whole.
# ---------------------------------------------------------------------------
JSON_ARRAY_KEYS = ("standard_charge_information", "standard_charges", "charges")


def detect_json_array_key(url: str) -> Optional[str]:
    """
    Read just the head of the file to find which top-level array holds the
    data. Deliberately does NOT catch requests exceptions (a 403/5xx/timeout
    here must propagate to the caller so the hospital is recorded as
    unreachable, not as "empty" — swallowing it here previously made a
    server-side access block indistinguishable from a genuinely empty file.
    """
    with SESSION.get(url, stream=True, headers=UA, timeout=120) as resp:
        resp.raise_for_status()
        head = b""
        for chunk in resp.iter_content(65536):
            head += chunk
            if len(head) > 400_000:
                break
        text = head.decode("utf-8", "replace")
        for key in JSON_ARRAY_KEYS:
            if re.search(rf'"{key}"\s*:\s*\[', text):
                return key
    return None


class _BomStrippedReader:
    """
    Wrap a binary reader and drop a leading UTF-8 BOM if present.

    Some hospitals (Stanford Health Care, MemorialCare) serve their JSON with
    a BOM prefix. ijson's parser rejects it as a lexical error; json.loads
    tolerates it. The BOM can only appear at byte 0 of the stream, so we read
    the first chunk once and pass the rest through untouched.
    """

    def __init__(self, reader):
        head = reader.read(65536)
        self._rest = reader
        self._buf = io.BytesIO(head[3:] if head.startswith(b"\xef\xbb\xbf") else head)

    def read(self, n=-1):
        out = self._buf.read(n)
        while True:
            if n == -1:
                chunk = self._rest.read(65536)
                if not chunk:
                    return out or b""
                out += chunk
                continue
            if len(out) >= n:
                return out
            chunk = self._rest.read(n - len(out))
            if not chunk:
                return out
            out += chunk


def stream_json_items(url: str, array_key: str) -> Iterator[dict]:
    """
    Stream items out of a large JSON file without loading it into memory.
    Raises if ijson is missing rather than yielding nothing — a missing
    dependency is an environment problem, not evidence the file is empty,
    and silently returning [] previously made the two indistinguishable.
    """
    import ijson
    with SESSION.get(url, stream=True, headers=UA, timeout=600) as resp:
        resp.raise_for_status()
        resp.raw.decode_content = True
        for item in ijson.items(_BomStrippedReader(resp.raw), f"{array_key}.item"):
            yield item


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        return round(f, 2) if f > 0 else None
    except (TypeError, ValueError):
        return None


def extract_prices_json(hospital_id: str, url: str, verbose: bool = True) -> list[dict]:
    """Parse a CMS-schema JSON price file."""
    array_key = detect_json_array_key(url)
    if not array_key:
        if verbose:
            print("      JSON file, but no recognized standard-charge array found.")
        return []
    if verbose:
        print(f"      JSON format, reading '{array_key}'")

    found, scanned, types_seen, samples = [], 0, {}, []
    all_codes: dict[str, dict] = {}
    # Mirror the CSV path so JSON-file hospitals also populate hospital_meta
    # and the drug-comparison table: track cash-priced codes and J-code drugs.
    coded_with_cash: set = set()
    drugs: dict[str, dict] = {}
    loc_c = None
    for item in stream_json_items(url, array_key):
        scanned += 1
        codes = item.get("code_information") or item.get("codes") or []
        if isinstance(codes, dict):
            codes = [codes]

        # Catalogue capture is INDEPENDENT of the curated 58-procedure match:
        # every code in the file with a cash price belongs in the search
        # catalogue, same as the CSV path. Gating this on match_code() meant
        # shared multi-facility JSON files (Providence, Stanford, UCLA,
        # MemorialCare) only catalogued codes for whichever hospital happened
        # to be harvested first — every "reused, same file as ..." hospital
        # got prices but no searchable codes.
        desc = clean_text(item.get("description"))
        charges = item.get("standard_charges") or []
        if isinstance(charges, dict):
            charges = [charges]
        if loc_c is None:
            loc_c = (item.get("location_name") or item.get("hospital_location")
                     or item.get("location") or "")

        for c in codes:
            code = str(c.get("code", "")).strip()
            ctype = str(c.get("type", "")).strip()
            if ctype:
                types_seen[norm_type(ctype)] = types_seen.get(norm_type(ctype), 0) + 1
            if len(samples) < 12 and code and code not in samples:
                samples.append(f"{code}[{ctype or '?'}]")
            nt = norm_type(ctype)
            if code and nt in ("CPT", "HCPCS", "MSDRG", "DRG", "APC") \
                    and len(all_codes) < MAX_CODES_PER_HOSPITAL:
                cat_key = f"{nt}:{code.strip().upper()}"
                for ch in charges:
                    cash = _num(ch.get("discounted_cash"))
                    if not cash:
                        # Some files (UCLA Health, Hollywood Presbyterian)
                        # publish no discounted_cash at all — fall back to the
                        # minimum listed charge, then the lowest negotiated
                        # payer rate, so the code is still searchable.
                        cash = _num(ch.get("minimum"))
                    if not cash:
                        for p in (ch.get("payers_information") or []):
                            v = (_num(p.get("standard_charge_dollar"))
                                 or _num(p.get("estimated_amount")))
                            if v and (not cash or v < cash):
                                cash = v
                    if not cash:
                        continue
                    # A zero-dollar "cash price" on an implant or supply line
                    # means "billed through the device biller", not free care —
                    # _num() turns "0.00" into falsy 0.0, so this guard is the
                    # whole defence.
                    prev = all_codes.get(cat_key)
                    if not prev or cash < prev["cash"]:
                        all_codes[cat_key] = {
                            "d": clean_text(desc, 70),
                            "cash": round(cash),
                            "gross": (_num(ch.get("gross_charge"))
                                      and round(_num(ch.get("gross_charge")))) or None,
                        }
                    coded_with_cash.add(f"{nt}:{code.strip().upper()}")
                    # HCPCS J-codes are facility-administered drugs. Capture
                    # them (keyed by code+unit so we never compare per-mg
                    # against per-vial) exactly as the CSV path does, so the
                    # drug-comparison table includes JSON-file hospitals.
                    if nt == "HCPCS" and code.upper().startswith("J"):
                        unit = clean_text(ch.get("drug_unit_of_measurement")
                                          or ch.get("drug_unit") or "", 20)
                        utype = clean_text(ch.get("drug_type_of_measurement")
                                           or ch.get("drug_type") or "", 20)
                        ukey = f"{code.upper()}|{unit.lower()}|{utype.lower()}"
                        dd = drugs.setdefault(ukey, {
                            "code": code.upper(), "unit": unit,
                            "unit_type": utype,
                            "description": clean_text(desc, 90),
                            "cash": cash,
                            "gross": _num(ch.get("gross_charge")),
                        })
                        if cash < dd["cash"]:
                            dd["cash"] = cash

        pid = None
        for c in codes:
            hit = match_code(str(c.get("code", "")).strip(),
                             str(c.get("type", "")).strip())
            if hit:
                pid = hit
                break
        if not pid:
            continue

        resolved_ids = refine_by_description(pid, desc)

        for ch, pid in ((c, p) for c in charges for p in resolved_ids):
            base = {
                "hospital_id": hospital_id,
                "procedure": pid,
                "cash": _num(ch.get("discounted_cash")),
                "gross": _num(ch.get("gross_charge")),
                "min": _num(ch.get("minimum")),
                "max": _num(ch.get("maximum")),
                "location": str(loc_c).strip(),
                "description": desc,
            }
            payers = ch.get("payers_information") or []
            if isinstance(payers, dict):
                payers = [payers]
            if not payers:
                found.append({**base, "payer": None, "rate": None})
                continue
            for p in payers:
                rate = (_num(p.get("standard_charge_dollar"))
                        or _num(p.get("estimated_amount"))
                        or _num(p.get("standard_charge_negotiated_dollar")))
                name = payer_label(p.get("payer_name"), 80) or None
                plan = str(p.get("plan_name") or "").strip()
                if name and plan:
                    name = f"{name} {plan}"
                    # "All Payors Aetna PPO" style: re-check after joining
                    name = payer_label(name, 80)
                found.append({**base, "payer": name, "rate": rate})

    if verbose:
        print(f"      scanned {scanned:,} items | code types seen: "
              f"{dict(sorted(types_seen.items(), key=lambda x: -x[1])[:6])}")
        if all_codes:
            print(f"      coverage: {len(all_codes):,} codes catalogued for search")
        if not found:
            print(f"      NO MATCHES. Sample codes in file: {samples}")

    # Write the per-hospital catalogue (same as the CSV path) so JSON-file
    # hospitals — e.g. HCA's CMS-schema files — also power code search.
    if all_codes and CATALOGUE_DIR is not None:
        try:
            CATALOGUE_DIR.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", hospital_id)
            (CATALOGUE_DIR / f"{safe}.json").write_text(
                json.dumps(all_codes, separators=(",", ":")))
            if verbose:
                print(f"      [DEBUG] wrote catalogue {safe}.json ({len(all_codes)} codes)")
        except OSError as e:
            print(f"      could not save catalogue: {e}")

    # Build the per-hospital metadata the merge step needs for the drug table
    # and hospital_meta. The JSON path previously skipped this entirely, so
    # every JSON-file hospital was priced and searchable yet invisible to the
    # drug-comparison table and hospital_meta (this is what dropped Paradise
    # Valley Hospital in San Diego).
    meta = {"quality": {}, "codes_with_cash": len(coded_with_cash),
            "catalogued": len(all_codes), "drugs": drugs}
    if found:
        found[0]["_meta"] = meta
    elif all_codes and CATALOGUE_DIR is not None:
        # Zero curated matches but real data: carry _meta on a record with an
        # empty procedure key. merge_shards skips empty-procedure records when
        # building the site table, so this cannot leak a blank procedure.
        found.append({"hospital_id": hospital_id, "procedure": "",
                      "cash": None, "gross": None, "min": None, "max": None,
                      "payer": None, "rate": None,
                      "payers": {}, "description": "", "_meta": meta})

    return found


def col(keys, *needles) -> Optional[str]:
    """CMS templates vary (tall vs wide, v1 vs v2). Match columns loosely."""
    for n in needles:
        for k in keys:
            if n in k:
                return k
    return None


def norm_code(v: str) -> str:
    """Codes appear as '470', '0470', '70551 '. Compare them consistently."""
    v = re.sub(r"[^A-Za-z0-9]", "", str(v or "").upper())
    return v.lstrip("0") or v


def norm_type(v: str) -> str:
    """'MS-DRG', 'MSDRG', 'DRG', 'CPT®' -> comparable form."""
    return re.sub(r"[^A-Z0-9]", "", str(v or "").upper())


# Build a fast lookup: normalized code -> list of (normalized type, procedure id)
_CODE_INDEX: dict[str, list[tuple[str, str]]] = {}
for (_t, _c), _pid in TARGET_CODES.items():
    _CODE_INDEX.setdefault(norm_code(_c), []).append((norm_type(_t), _pid))


# Some codes cover more than one procedure and can only be separated by the
# item description. Maps a procedure id to (keyword, resulting id) rules.
DESCRIPTION_SPLITS = {
    "joint-replacement": [
        ("hip", "hip-replacement"),
        ("knee", "knee-replacement"),
    ],
}


def refine_by_description(pid: str, description: str) -> list[str]:
    """
    Resolve a shared code using the row's description, returning every
    procedure the row legitimately covers.

    MS-DRG 470's official title is "MAJOR HIP AND KNEE JOINT REPLACEMENT OR
    REATTACHMENT OF LOWER EXTREMITY WITHOUT MCC" — it names both, because the
    code genuinely covers both and the hospital's rate is the same either way.
    So an ambiguous row populates BOTH procedures rather than neither. Only a
    description naming one specifically narrows it to that one.
    """
    rules = DESCRIPTION_SPLITS.get(pid)
    if not rules:
        return [pid]
    d = (description or "").lower()
    hits = [target for kw, target in rules if kw in d]
    if len(hits) == 1:
        return hits
    return [target for _, target in rules]      # covers both


def match_code(code: str, ctype: str) -> Optional[str]:
    """Return the procedure id this code/type pair refers to, if any."""
    cands = _CODE_INDEX.get(norm_code(code))
    if not cands:
        return None
    ct = norm_type(ctype)
    for want_type, pid in cands:
        # Accept exact, either-direction substring (DRG vs MSDRG), a blank
        # type, or the interchangeable CPT/HCPCS pair.
        if (not ct
                or ct == want_type
                or want_type in ct or ct in want_type
                or (ct in ("CPT", "HCPCS") and want_type in ("CPT", "HCPCS"))):
            return pid
    return None


def find_code_columns(keys: list[str]) -> list[tuple[str, Optional[str]]]:
    """
    CMS tall format allows several code slots (code|1 .. code|4), each with its
    own type column. Hospitals commonly put a revenue code in slot 1 and the
    CPT in a later slot, so every slot must be checked.
    """
    pairs = []
    for k in keys:
        kl = k.lower().strip()
        if "code" not in kl or "type" in kl:
            continue
        if any(skip in kl for skip in ("zip", "postal", "geo")):
            continue
        type_col = None
        for cand in keys:
            cl = cand.lower()
            if cl.startswith(kl) and "type" in cl:
                type_col = cand
                break
        if type_col is None:
            type_col = col(keys, kl + "|type", kl + "_type", "code_type", "code|1|type")
        pairs.append((k, type_col))
    return pairs


# Wide format embeds the payer in the column name:
#   standard_charge|aetna hmo/ppo|negotiated_dollar
# Tall format instead has one payer_name column plus standard_charge|negotiated_dollar.
WIDE_RATE_RE = re.compile(
    r"^standard_charge\|(?P<payer>.+?)\|(?:negotiated_dollar|negotiated_rate)$")
WIDE_ALT_RE = re.compile(
    r"^(?:estimated_amount|median_amount)\|(?P<payer>.+?)$")


def find_wide_payers(keys: list[str]) -> dict[str, dict]:
    """Map payer name -> {rate column, fallback column} for wide-format files."""
    payers: dict[str, dict] = {}
    for k in keys:
        m = WIDE_RATE_RE.match(k.strip().lower())
        if m:
            payers.setdefault(m.group("payer").strip(), {})["rate"] = k
    for k in keys:
        m = WIDE_ALT_RE.match(k.strip().lower())
        if m:
            payers.setdefault(m.group("payer").strip(), {})["alt"] = k
    return payers


# Payer labels that name no actual plan. Some hospitals (e.g. TidalHealth
# Peninsula) publish one generic "All Payors" rate for every contract. It is
# a real negotiated rate, but it is not attributable to any plan a patient
# selects, so it must not enter the per-payer table — it stays as the cash
# price instead.
GENERIC_PAYER_LABELS = {
    "all payors", "all payers", "all payor", "all payer",
    "all plans", "all insurers", "any payor", "any payer",
}


def payer_label(v, limit: int = 80) -> str | None:
    """clean_text for payer names, with generic labels collapsed to None."""
    s = clean_text(v, limit)
    return None if s.lower() in GENERIC_PAYER_LABELS else s


def clean_text(v, limit: int = 120) -> str:
    """
    Normalise hospital-supplied text before it reaches the published data.
    The site escapes on output, but keeping junk out of the files means a
    stray control character or a megabyte-long description can't degrade the
    data or the page. Defence at both ends.
    """
    s = str(v or "")
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def money(v) -> Optional[float]:
    if v in (None, ""):
        return None
    s = re.sub(r"[^\d.]", "", str(v))
    if not s or s.count(".") > 1:
        return None
    try:
        f = float(s)
        return round(f, 2) if f > 0 else None
    except ValueError:
        return None


# Bound per-hospital capture. A malformed file claiming a million codes
# shouldn't be able to exhaust memory mid-run.
MAX_CODES_PER_HOSPITAL = 60_000

# Set per region in main(); each hospital's catalogue is written here.
CATALOGUE_DIR = None


def extract_prices(hospital_id: str, url: str, verbose: bool = True,
                   capture_all: bool = True) -> list[dict]:
    """
    Pull only rows matching TARGET_CODES, capturing cash price and payer rates.
    Prints what it detected so a zero-row result is diagnosable without
    re-downloading a very large file.
    """
    ends_json = url.lower().split("?")[0].endswith(".json")
    ends_zip = url.lower().split("?")[0].endswith(".zip")
    # The URL extension is only a hint: UF Health serves a zip with no
    # extension at all, and AdventHealth serves JSON from a download.aspx
    # URL. Sniff the actual bytes rather than trusting the URL, but keep the
    # extension as a fallback in case a HEAD-like sniff request fails.
    try:
        kind = sniff_content_kind(url)
    except requests.RequestException:
        kind = "json" if ends_json else ("zip" if ends_zip else "csv")

    if kind == "json" or (kind == "csv" and ends_json):
        return extract_prices_json(hospital_id, url, verbose=verbose)

    row_source = stream_zip_rows if (kind == "zip" or (kind == "csv" and ends_zip)) else stream_rows

    found: list[dict] = []
    keys = None
    code_pairs: list[tuple[str, Optional[str]]] = []
    cash_c = gross_c = payer_c = rate_c = desc_c = loc_c = None
    dunit_c = dtype_c = None
    median_c = min_c = max_c = None
    wide_payers: dict[str, dict] = {}
    scanned = 0
    types_seen: dict[str, int] = {}
    sample_codes: list[str] = []
    # CMS requires a dollar amount wherever one can be expressed. Hospitals
    # that answer with "percentage" or "algorithm" instead are technically
    # compliant but practically useless to a patient. Nobody measures how
    # often that happens; we can, because we're reading every row anyway.
    quality = {"dollar": 0, "percentage": 0, "algorithm": 0}
    # Coverage: how many distinct billing codes this hospital publishes a cash
    # price for. CMS requires 300 shoppable services; nobody aggregates how
    # many hospitals actually meet it.
    coded_with_cash: set = set()
    # Full-catalogue capture. The curated 58 procedures keep their payer-level
    # detail; everything else is stored as cash + gross only. That's the
    # difference between 26 MB and 860 MB nationally, and someone searching an
    # obscure code overwhelmingly wants the cash price.
    all_codes: dict[str, dict] = {}
    # Drugs are billed under HCPCS "J" codes. Rather than guess which J-code
    # maps to which drug — a good way to publish wrong data — capture them all
    # with their descriptions and let the merge step keep the ones that appear
    # at enough hospitals to compare.
    drugs: dict[str, dict] = {}

    for row in row_source(url):
        if "_raw_json_line" in row:
            continue
        scanned += 1

        if keys is None:
            keys = list(row.keys())
            code_pairs = find_code_columns(keys)
            cash_c = col(keys, "discounted_cash", "cash_price", "self_pay", "cash")
            gross_c = col(keys, "gross_charge", "gross")
            payer_c = col(keys, "payer_name", "payer")
            rate_c = col(keys, "negotiated_dollar", "negotiated_rate", "negotiated")
            # CY2026 rule: when a contract is a percentage or algorithm rather
            # than a flat dollar amount, hospitals must publish actual allowed
            # amounts instead. Use those when no dollar rate is present.
            median_c = col(keys, "median_amount", "allowed_amount")
            min_c = col(keys, "standard_charge|min", "_min", "minimum")
            max_c = col(keys, "standard_charge|max", "_max", "maximum")
            desc_c = col(keys, "description")
            loc_c = col(keys, "location_name", "hospital_location", "location")
            dunit_c = col(keys, "drug_unit_of_measurement", "drug_unit")
            dtype_c = col(keys, "drug_type_of_measurement", "drug_type")
            wide_payers = find_wide_payers(keys)
            if verbose:
                print(f"      columns: {len(keys)} | code slots: "
                      f"{[c for c, _ in code_pairs]}")
                if wide_payers:
                    print(f"      WIDE format: {len(wide_payers)} payer columns "
                          f"e.g. {list(wide_payers)[:3]}")
                else:
                    print(f"      TALL format: payer={payer_c} rate={rate_c}")
                print(f"      cash={cash_c} gross={gross_c}")

        row_cash = money(row.get(cash_c))
        if not row_cash:
            # Some files (Manatee Memorial, Lakewood Ranch) publish no
            # discounted_cash column at all — CMS still requires a dollar
            # amount somewhere. Fall back to minimum, then the lowest
            # negotiated dollar rate, mirroring the JSON path's chain, so
            # their codes stay searchable in the catalogue.
            row_cash = money(row.get(min_c)) or money(row.get(median_c))
            if not row_cash and wide_payers:
                vals = [money(row.get(w.get("rate") or w.get("alt")))
                        for w in wide_payers.values()]
                vals = [v for v in vals if v]
                row_cash = min(vals) if vals else None
        for code_c, type_c in code_pairs:
            code = (row.get(code_c) or "").strip()
            if not code:
                continue
            ctype = (row.get(type_c) or "").strip() if type_c else ""

            nt = norm_type(ctype)
            if row_cash and nt in ("CPT", "HCPCS", "MSDRG", "DRG", "APC"):
                key = f"{nt}:{code.strip().upper()}"
                coded_with_cash.add(f"{nt}:{norm_code(code)}")
                if capture_all and len(all_codes) < MAX_CODES_PER_HOSPITAL:
                    prev = all_codes.get(key)
                    # Keep the lowest cash price seen for a code: files repeat
                    # a code across settings, and the lower is the one a
                    # patient could actually be offered.
                    if not prev or row_cash < prev["cash"]:
                        all_codes[key] = {
                            "d": clean_text(row.get(desc_c), 70),
                            "cash": round(row_cash),
                            "gross": round(money(row.get(gross_c)) or 0) or None,
                        }

            # HCPCS J-codes are drugs administered in a facility.
            if nt == "HCPCS" and code.upper().startswith("J") and row_cash:
                key = code.upper()
                # Unit matters enormously: the same J-code priced per-mg at
                # one hospital and per-vial at another differs by thousands of
                # times, which is a measurement artefact, not a price finding.
                unit = clean_text(row.get(dunit_c), 20) if dunit_c else ""
                utype = clean_text(row.get(dtype_c), 20) if dtype_c else ""
                ukey = f"{key}|{unit.lower()}|{utype.lower()}"
                d = drugs.setdefault(ukey, {
                    "code": key,
                    "unit": unit,
                    "unit_type": utype,
                    "description": clean_text(row.get(desc_c), 90),
                    "cash": row_cash,
                    "gross": money(row.get(gross_c)),
                })
                if row_cash < d["cash"]:
                    d["cash"] = row_cash
            if len(sample_codes) < 12 and code not in sample_codes:
                sample_codes.append(f"{code}[{ctype or '?'}]")
            if ctype:
                types_seen[norm_type(ctype)] = types_seen.get(norm_type(ctype), 0) + 1

            pid = match_code(code, ctype)
            if not pid:
                continue

            pct_c = col(keys, "negotiated_percentage")
            algo_c = col(keys, "negotiated_algorithm")
            if money(row.get(rate_c)):
                quality["dollar"] += 1
            elif pct_c and str(row.get(pct_c) or "").strip():
                quality["percentage"] += 1
            elif algo_c and str(row.get(algo_c) or "").strip():
                quality["algorithm"] += 1

            base = {
                "hospital_id": hospital_id,
                "procedure": pid,
                "cash": money(row.get(cash_c)),
                "gross": money(row.get(gross_c)),
                "min": money(row.get(min_c)),
                "max": money(row.get(max_c)),
                "location": (row.get(loc_c) or "").strip() if loc_c else "",
                "description": clean_text(row.get(desc_c)),
            }

            # A shared code (MS-DRG 470) can cover more than one procedure.
            for resolved in refine_by_description(pid, row.get(desc_c) or ""):
                rec = {**base, "procedure": resolved}
                if wide_payers:
                    any_rate = False
                    for pname, cols in wide_payers.items():
                        rate = (money(row.get(cols.get("rate")))
                                or money(row.get(cols.get("alt"))))
                        if rate is None:
                            continue
                        any_rate = True
                        found.append({**rec, "payer": payer_label(pname, 80), "rate": rate})
                    if not any_rate:
                        found.append({**rec, "payer": None, "rate": None})
                else:
                    found.append({
                        **rec,
                        "payer": payer_label(row.get(payer_c), 80) or None,
                        "rate": money(row.get(rate_c)) or money(row.get(median_c)),
                    })
            break  # one code slot per row is enough

    if verbose:
        print(f"      scanned {scanned:,} rows | code types seen: "
              f"{dict(sorted(types_seen.items(), key=lambda x: -x[1])[:6])}")
        tot = sum(quality.values())
        if tot:
            print(f"      rate quality: {quality['dollar']*100//tot}% dollar amounts, "
                  f"{quality['percentage']*100//tot}% percentage-only, "
                  f"{quality['algorithm']*100//tot}% algorithm-only")
    if verbose:
        print(f"      coverage: {len(coded_with_cash):,} distinct codes with a "
              f"cash price | {len(drugs)} drug (J) codes | "
              f"{len(all_codes):,} codes catalogued for search")
    # The catalogue is written to its own file, once per hospital, and never
    # enters the prices file. The prices file is rewritten after every
    # hospital for checkpointing — carrying a 160 MB catalogue through that
    # would mean tens of gigabytes of pointless writes on a statewide run.
    meta = {"quality": quality,
            "codes_with_cash": len(coded_with_cash),
            "catalogued": len(all_codes),
            "drugs": drugs,
            "scanned": scanned, "std_types_seen": dict(types_seen)}
    if found:
        found[0]["_meta"] = meta
    elif CATALOGUE_DIR is not None:
        # Zero curated matches: the hospital still has a catalogue and drug
        # data, and merge_shards builds hospital_meta/drugs only from _meta
        # on a price record. Without a carrier record the hospital is priced
        # and searchable but invisible to the drug-comparison table (this is
        # what silently dropped Paradise Valley Hospital). The prices merge
        # skips records with an empty procedure key, so this carrier cannot
        # leak into the curated 58-procedure table.
        found.append({"hospital_id": hospital_id, "procedure": "",
                      "cash": None, "gross": None, "min": None, "max": None,
                      "payer": None, "rate": None,
                      "payers": {}, "description": "", "_meta": meta})
    if all_codes and CATALOGUE_DIR is not None:
        try:
            CATALOGUE_DIR.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", hospital_id)
            (CATALOGUE_DIR / f"{safe}.json").write_text(
                json.dumps(all_codes, separators=(",", ":")))
            if verbose:
                print(f"      [DEBUG] wrote catalogue {safe}.json ({len(all_codes)} codes)")
        except Exception as e:
            print(f"      could not save catalogue: {e}")
    if not found:
        print(f"      NO MATCHES. Sample codes in file: {sample_codes}")
    return found


def consolidate(rows: list[dict]) -> dict:
    """Collapse many raw rows into one record per hospital+procedure."""
    out: dict[str, dict] = {}
    for r in rows:
        k = f"{r['hospital_id']}|{r['procedure']}"
        rec = out.setdefault(k, {
            "hospital_id": r["hospital_id"], "procedure": r["procedure"],
            "cash": None, "gross": None, "min": None, "max": None,
            "payers": {}, "description": r["description"],
        })
        if r.get("min") and not rec["min"]:
            rec["min"] = r["min"]
        if r.get("max") and not rec["max"]:
            rec["max"] = r["max"]
        if r.get("cash") and not rec["cash"]:
            rec["cash"] = r["cash"]
        if r.get("gross") and not rec["gross"]:
            rec["gross"] = r["gross"]
        # _meta carrier records (zero curated matches) carry no payer/rate.
        if r.get("payer") and r.get("rate"):
            rec["payers"][r["payer"]] = r["rate"]
        if r.get("_meta") and "_meta" not in rec:
            rec["_meta"] = r["_meta"]
    return out


def probe(url: str, rows: int = 40):
    """
    Peek at a price file's structure without downloading the whole thing.
    Use this to diagnose a hospital that returns zero matches, instead of
    waiting through another full run.
    """
    print(f"probing {url}")

    if url.lower().split("?")[0].endswith(".json"):
        try:
            key = detect_json_array_key(url)
        except requests.RequestException as e:
            print(f"  could not inspect JSON head: {e}")
            return
        print(f"  JSON file. standard-charge array: {key or 'NOT FOUND'}")
        if not key:
            print("  Top of file:")
            with SESSION.get(url, stream=True, headers=UA, timeout=120) as r:
                r.raise_for_status()
                head = next(r.iter_content(4000), b"")
            print("  " + head.decode("utf-8", "replace")[:1500])
            return
        shown = 0
        for item in stream_json_items(url, key):
            codes = item.get("code_information") or []
            charges = item.get("standard_charges") or []
            payers = (charges[0].get("payers_information") if charges else []) or []
            print(f"    {str(item.get('description',''))[:52]:54s} "
                  f"codes={[(c.get('code'), c.get('type')) for c in codes][:3]}")
            if shown == 0 and charges:
                print(f"      charge keys: {sorted(charges[0].keys())}")
                if payers:
                    print(f"      payer keys:  {sorted(payers[0].keys())}")
            shown += 1
            if shown >= rows:
                break
        return

    seen = 0
    for row in stream_rows(url):
        if "_raw_json_line" in row:
            print("  (unexpected JSON content)")
            return
        if seen == 0:
            print(f"  columns ({len(row)}):")
            for k in row:
                print(f"    - {k}")
            print(f"  detected code slots: {find_code_columns(list(row))}")
            print("  first rows:")
        vals = {k: v for k, v in list(row.items())[:8] if v}
        print(f"    {vals}")
        seen += 1
        if seen >= rows:
            break


# ---------------------------------------------------------------------------
# CONDITIONAL FETCHING
# Hospitals must update these files at least annually; most change quarterly at
# most. Re-downloading a 3GB file that hasn't changed is the single biggest
# waste in a refresh. Store each file's ETag / Last-Modified and ask the server
# whether it changed — a 304 response means we skip the download entirely.
# ---------------------------------------------------------------------------
def file_unchanged(url: str, cache: dict) -> bool:
    """True if the server says this file hasn't changed since we last read it.

    SAS URLs rotate their query string every signing; match on the blob path
    so a re-signed link still hits the cached validators.
    """
    entry = cache.get(url) or cache.get(base_url(url))
    if not entry:
        return False
    headers = {}
    if entry.get("etag"):
        headers["If-None-Match"] = entry["etag"]
    if entry.get("last_modified"):
        headers["If-Modified-Since"] = entry["last_modified"]
    if not headers:
        return False
    try:
        r = SESSION.get(url, headers=headers, stream=True, timeout=60)
        r.close()
        if r.status_code == 304:
            return True
        # Some servers ignore conditional headers but still report size.
        clen = r.headers.get("Content-Length")
        if (clen and entry.get("length") and clen == entry["length"]
                and r.headers.get("ETag", entry.get("etag")) == entry.get("etag")):
            return True
    except requests.RequestException:
        pass
    return False


def remember_file(url: str, cache: dict):
    """Record validators so the next run can ask 'has this changed?'.

    Keyed by blob path (query string stripped) so a re-signed SAS link for the
    same file still matches on the next run.
    """
    try:
        r = SESSION.get(url, stream=True, timeout=60)
        cache[base_url(url)] = {
            "etag": r.headers.get("ETag"),
            "last_modified": r.headers.get("Last-Modified"),
            "length": r.headers.get("Content-Length"),
            "seen": None,
        }
        r.close()
    except requests.RequestException:
        pass


# ---------------------------------------------------------------------------
# SCAN STATUS TRACKING
# Records what happened to every hospital on every attempt, so the site can
# show why a hospital has no prices and how stale the answer is — and so
# repeat runs don't re-hammer servers we already read successfully.
# ---------------------------------------------------------------------------
STATUS_OK = "ok"                  # prices collected
STATUS_NO_FILE = "no_file"        # nothing published at the standard location
STATUS_UNREACHABLE = "unreachable"  # published but server refused / timed out
STATUS_WRONG_FILE = "wrong_file"  # only found a file belonging to another facility
STATUS_UNMATCHED_FORMAT = "unmatched_format"  # file is this hospital's but carries only internal CDM codes (no CPT/HCPCS/DRG) — nothing cross-hospital comparable
STATUS_EMPTY = "empty"            # file parsed but contained none of our procedures
STATUS_EXEMPT = "exempt"          # federal facility, rule doesn't apply

# 45 CFR 180 applies to Medicare-enrolled hospitals and non-Medicare
# institutions licensed as a hospital by a State. Federal facilities are not
# State-licensed, so a missing file there is not a compliance question.
FEDERAL_MARKERS = ("veterans affairs", "va medical", "va san diego",
                   "naval", "nmc ", "nh ", "army", "air force",
                   "department of defense", "military")


def is_federal(name: str, ownership: str = "") -> bool:
    blob = f"{name} {ownership}".lower()
    return any(m in blob for m in FEDERAL_MARKERS)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def days_since(iso: str) -> float:
    from datetime import date
    try:
        y, m, d = (int(x) for x in iso.split("T")[0].split("-"))
        return (date.today() - date(y, m, d)).days
    except Exception:
        return 1e6


def verify_code(url: str, code: str, limit: int = 6):
    """
    Print the raw rows a price file holds for one billing code, with every
    column, plus the values this pipeline extracts from them.

    This is the check that proves a number on the site is the number in the
    hospital's file — not a plausible-looking figure read from the wrong
    column. Use it whenever a price looks surprising.
    """
    print(f"looking for code {code} in {url}\n")
    want = norm_code(code)
    shown = 0

    if url.lower().split("?")[0].endswith(".json"):
        key = detect_json_array_key(url)
        if not key:
            print("  no standard-charge array found")
            return
        for item in stream_json_items(url, key):
            codes = item.get("code_information") or []
            if not any(norm_code(str(c.get("code", ""))) == want for c in codes):
                continue
            print(f"  description: {item.get('description','')}")
            print(f"  codes: {[(c.get('code'), c.get('type')) for c in codes]}")
            for ch in (item.get("standard_charges") or []):
                print(f"    gross={ch.get('gross_charge')} "
                      f"cash={ch.get('discounted_cash')} "
                      f"min={ch.get('minimum')} max={ch.get('maximum')} "
                      f"setting={ch.get('setting')}")
                for p in (ch.get("payers_information") or [])[:6]:
                    print(f"      {p.get('payer_name')} / {p.get('plan_name')}: "
                          f"dollar={p.get('standard_charge_dollar')} "
                          f"est={p.get('estimated_amount')}")
            shown += 1
            print()
            if shown >= limit:
                break
        if not shown:
            print(f"  code {code} not present in this file")
        return

    keys = None
    code_pairs = []
    for row in stream_rows(url):
        if keys is None:
            keys = list(row.keys())
            code_pairs = find_code_columns(keys)
        if not any(norm_code(row.get(c, "")) == want for c, _ in code_pairs):
            continue
        print(f"  --- match {shown+1} ---")
        for k, v in row.items():
            if str(v).strip():
                print(f"    {k} = {v}")
        shown += 1
        print()
        if shown >= limit:
            break
    if not shown:
        print(f"  code {code} not present in this file")
    else:
        print(f"  The pipeline reads 'standard_charge|discounted_cash' as the "
              f"cash price\n  and 'standard_charge|gross' as the list charge. "
              f"Compare those above\n  against what the site displays.")


# ===========================================================================
# MAIN
# ===========================================================================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="san-diego", choices=list(REGIONS))
    ap.add_argument("--stage", default="all",
                    choices=["all", "registry", "geocode", "prices",
                             "probe", "verify"])
    ap.add_argument("--url", default="", help="file URL for --stage probe/verify")
    ap.add_argument("--code", default="", help="billing code to look up with --stage verify")
    ap.add_argument("--shard", type=int, default=0, help="which shard (0-indexed)")
    ap.add_argument("--shards", type=int, default=1, help="total shards")
    ap.add_argument("--limit", type=int, default=0, help="cap hospitals, for testing")
    ap.add_argument("--debug", action="store_true", help="print a sample CMS record")
    ap.add_argument("--max-age", type=int, default=30,
                    help="skip hospitals whose data succeeded within this many days")
    ap.add_argument("--refresh-all", action="store_true",
                    help="ignore --max-age and re-scan every hospital")
    ap.add_argument("--only", default="",
                    help="comma-separated hospital ids or name fragments to scan")
    ap.add_argument("--workers", type=int, default=4,
                    help="hospitals to download concurrently (one per host)")
    ap.add_argument("--cooldown-days", type=int, default=1,
                    help="days to leave a host alone after it refuses connections")
    ap.add_argument("--no-type-filter", action="store_true",
                    help="keep every facility type (use if the type filter finds nothing)")
    args = ap.parse_args()

    if args.stage == "verify":
        if not (args.url and args.code):
            print("--stage verify needs --url and --code", file=sys.stderr)
            sys.exit(1)
        verify_code(args.url, args.code)
        return

    if args.stage == "probe":
        if not args.url:
            print("--stage probe needs --url", file=sys.stderr)
            sys.exit(1)
        probe(args.url)
        return

    DATA.mkdir(exist_ok=True)
    reg_path = DATA / f"{args.region}-hospitals.json"
    price_path = DATA / f"{args.region}-prices.json"

    # --- registry ---
    if args.stage in ("all", "registry"):
        print(f"[registry] fetching {REGIONS[args.region]['label']} from CMS...")
        hospitals = fetch_registry(args.region, debug=args.debug,
                                   type_filter=not args.no_type_filter)
        if args.limit:
            hospitals = hospitals[: args.limit]

        # Carry forward work already done. Rebuilding from scratch would throw
        # away every geocode and every discovered file URL, forcing a full
        # re-geocode (and a fresh hammering of the Census API) on every run.
        prior_reg = {h["id"]: h for h in load_json(reg_path, [])}
        reused = 0
        for h in hospitals:
            old = prior_reg.get(h["id"])
            if not old:
                continue
            if old.get("lat") is not None:
                h["lat"], h["lng"] = old["lat"], old["lng"]
                reused += 1
            # Keep a discovered URL, but never override a hand-verified one.
            # Strip any query string on the way back in: a registry written
            # before the SAS-stripping fix still holds signed URLs, and copying
            # one verbatim re-leaks a live token into the committed file.
            if not h.get("mrf_url") and old.get("mrf_url"):
                h["mrf_url"] = base_url(old["mrf_url"])
                h["verified_source"] = old.get("verified_source", False)
        print(f"[registry] {len(hospitals)} hospitals "
              f"({reused} coordinates reused from previous run)")
        reg_path.write_text(json.dumps(hospitals, indent=1))
    else:
        hospitals = json.loads(reg_path.read_text())

    # --- geocode ---
    if args.stage in ("all", "geocode"):
        todo = [h for h in hospitals if h.get("lat") is None]
        if todo:
            print(f"[geocode] {len(todo)} need coordinates "
                  f"({len(hospitals) - len(todo)} already located)")
        print(f"[geocode] resolving {len(todo)} addresses...")
        ok = 0
        for i, h in enumerate(todo, 1):
            if geocode(h):
                ok += 1
            if i % 25 == 0:
                print(f"    {i}/{len(todo)} ({ok} located)")
            time.sleep(0.15)
        print(f"[geocode] {ok}/{len(todo)} located")
        reg_path.write_text(json.dumps(hospitals, indent=1))

    # --- prices ---
    if args.stage in ("all", "prices"):
        from datetime import date
        today = date.today().isoformat()

        global CATALOGUE_DIR
        CATALOGUE_DIR = DATA / f"{args.region}-catalogue"

        status_path = DATA / f"{args.region}-status.json"
        status = load_json(status_path, {})
        prev_prices = load_json(price_path, {})
        cooldowns = load_json(DATA / "host-cooldowns.json", {})
        http_cache = load_json(DATA / "file-cache.json", {})

        only = [s.strip().lower() for s in args.only.split(",") if s.strip()]

        # run_scope is every hospital this RUN covers across all shards. Used
        # for preservation, so shard 0 doesn't restore stale records for a
        # hospital shard 1 is refreshing right now.
        run_scope = hospitals
        if only:
            run_scope = [h for h in run_scope
                         if any(o in h["id"].lower() or o in h["name"].lower()
                                for o in only)]
        shard = [h for i, h in enumerate(run_scope) if i % args.shards == args.shard]

        print(f"[prices] shard {args.shard+1}/{args.shards}: {len(shard)} hospitals")
        all_rows: list[dict] = []
        stats = {"found": 0, "skipped": 0, "unchanged": 0, "no_mrf": 0,
                 "error": 0, "wrong_file": 0, "exempt": 0, "cooled": 0}
        url_users: dict[str, list[str]] = {}
        cache: dict[str, list[dict]] = {}
        last_host_time: dict[str, float] = {}

        def host_of(u: str) -> str:
            return u.split("/")[2] if "//" in u else u

        def be_polite(u: str):
            host = host_of(u)
            wait = 2.0 - (time.time() - last_host_time.get(host, 0))
            if wait > 0:
                time.sleep(wait)
            last_host_time[host] = time.time()

        def host_cooling(u: str) -> bool:
            c = cooldowns.get(host_of(u))
            return bool(c and days_since(c) < args.cooldown_days)

        def cool_host(u: str):
            cooldowns[host_of(u)] = today

        def filter_to_location(rows, hospital_name):
            locs = {r.get("location") for r in rows if r.get("location")}
            if len(locs) <= 1:
                return rows
            keep = [r for r in rows if names_match(hospital_name, r.get("location", ""))]
            print(f"      file covers {len(locs)} locations; "
                  f"kept {len(keep)}/{len(rows)} rows for this hospital")
            return keep if keep else rows

        def record(h, st, detail="", rows=0, url=None, reparsed=True, catalogued=None):
            # last_success means "we actually downloaded and parsed this file".
            # last_verified means "we confirmed the data is current" -- either by
            # parsing it or by the server saying the file is byte-identical.
            # Keeping them apart stops a 304 from making old data look freshly
            # harvested, while still letting the cheap path skip the download.
            prior = status.get(h["id"], {})
            ok = st == STATUS_OK
            status[h["id"]] = {
                "name": h["name"],
                "status": st,
                "detail": detail,
                "rows": rows if st == STATUS_OK
                        else (0 if st == STATUS_UNMATCHED_FORMAT
                              else prior.get("rows", 0)),
                "source_url": url or prior.get("source_url"),
                "last_attempt": today,
                "last_success": today if ok and reparsed else prior.get("last_success"),
                "last_verified": today if ok else (prior.get("last_verified")
                                                   or prior.get("last_success")),
                "attempts": prior.get("attempts", 0) + 1,
                "consecutive_failures": 0 if st == STATUS_OK
                                        else prior.get("consecutive_failures", 0) + 1,
                "rule_applies": not is_federal(h["name"], h.get("system", "")),
                "catalogued": (catalogued if catalogued is not None
                               else prior.get("catalogued", 0)),
            }

        def carry_over(h):
            """Reuse prices already collected for a hospital we're skipping."""
            kept = {k: v for k, v in prev_prices.items()
                    if v.get("hospital_id") == h["id"]}
            return kept

        carried: dict[str, dict] = {}
        cat_run_urls: dict[str, list] = {}   # base_url -> hospital ids catalogued this run
        import threading
        from concurrent.futures import ThreadPoolExecutor
        lock = threading.Lock()

        def checkpoint():   # callers may be on worker threads
            """
            Write results after every hospital.

            Runs take 30-60 minutes and download gigabytes. Writing only at the
            end means a timeout, a cancelled job, or one unhandled error throws
            away every hospital already processed. Writing as we go costs
            milliseconds and makes any interrupted run resumable.
            """
            with lock:
                snapshot = list(all_rows)
                carried_snapshot = dict(carried)
            partial = consolidate(snapshot)
            partial.update(carried_snapshot)
            touched_now = {h["id"] for h in run_scope}
            for k, rec in prev_prices.items():
                if rec.get("hospital_id") in touched_now:
                    continue
                partial.setdefault(k, rec)
            try:
                price_path.write_text(json.dumps(partial, indent=1))
                status_path.write_text(json.dumps(status, indent=1))
                (DATA / "host-cooldowns.json").write_text(json.dumps(cooldowns, indent=1))
                (DATA / "file-cache.json").write_text(json.dumps(http_cache, indent=1))
                (DATA / "file-cache.json").write_text(json.dumps(http_cache, indent=1))
                reg_path.write_text(json.dumps(hospitals, indent=1))
            except Exception as e:
                print(f"      checkpoint write failed: {e}")

        if args.shards > 1:
            price_path = DATA / f"{args.region}-prices-{args.shard}.json"

        def handle(h):
            """Process one hospital. Shared state is mutated under a lock."""
            prior = status.get(h["id"], {})

            # Federal facilities: the rule doesn't reach them, so don't keep trying.
            if is_federal(h["name"], h.get("system", "")):
                record(h, STATUS_EXEMPT, "federal facility; not State-licensed")
                stats["exempt"] += 1
                print(f"    – {h['name']}: federal facility, rule does not apply")
                return

            # Already have fresh data? Leave the server alone.
            existing = carry_over(h)
            # Status files written before last_verified existed only have
            # last_success; fall back to it so they don't all force a rescan.
            verified = prior.get("last_verified") or prior.get("last_success")
            fresh = (prior.get("status") == STATUS_OK
                     and verified
                     and days_since(verified) < args.max_age
                     and bool(existing))     # status says OK but data is gone -> rescan
            if (prior.get("status") == STATUS_OK and not existing
                    and not args.refresh_all):
                print(f"    ↻ {h['name']}: marked current but no records found; "
                      f"re-scanning")
            if fresh and not args.refresh_all and not only:
                kept = existing
                carried.update(kept)
                stats["skipped"] += 1
                age = int(days_since(verified))
                print(f"    · {h['name']}: skipped, {len(kept)} records "
                      f"already collected {age}d ago")
                return

            url = h.get("mrf_url")
            # SAS tokens in hospital URLs expire; re-resolve the current signed
            # link from the hospital's cms-hpt.txt before using a stored one.
            if url and is_sas(url):
                manifest_domain = (manifest_domain_for(h)
                                   or resolve_source(h.get("name", ""))[1]
                                   or urllib.parse.urlparse(url).netloc)
                live, host_changed = refresh_sas_url(url, domain=manifest_domain)
                if live:
                    print(f"    ↻ {h['name']}: SAS token refreshed from "
                          f"{manifest_domain}/cms-hpt.txt")
                else:
                    print(f"    ! {h['name']}: stored SAS link no longer published; "
                          f"re-discovering current file")
                url = live or base_url(url)
            elif url and not is_sas(url) and ".blob.core.windows.net/" in url \
                    and "/pt-final-posting-files/" in url:
                # Stored blob path without a (now-expired) token. The manifest
                # may have rotated to a different account, so look the file up
                # by its basename on the hospital's current cms-hpt.txt first;
                # fall back to trying the unsigned path as-is.
                manifest_domain = (manifest_domain_for(h)
                                   or resolve_source(h.get("name", ""))[1]
                                   or urllib.parse.urlparse(url).netloc)
                live, host_changed = refresh_sas_url(url, domain=manifest_domain)
                if live:
                    print(f"    ↻ {h['name']}: current link resolved from "
                          f"{manifest_domain}/cms-hpt.txt"
                          + (" (host changed)" if host_changed else ""))
                url = live or base_url(url)
            if url and host_cooling(url):
                carried.update(carry_over(h))
                stats["cooled"] += 1
                print(f"    · {h['name']}: {host_of(url)} is cooling down "
                      f"after refusing connections; skipping today")
                return

            if not url:
                # Prefer an explicit manifest override (a post-merger parent or
                # per-state subdomain) over the registry domain: the registry
                # keeps the pre-merger host, which may 403 or 404 while the
                # parent publishes a full multi-facility manifest. Without this
                # the override only applied to the SAS/blob refresh path above,
                # so a hospital with no stored mrf_url never saw it — 18 MI
                # Spectrum/Beaumont hospitals kept probing the dead 403 hosts.
                domain = (manifest_domain_for(h)
                          or h.get("domain")
                          or resolve_source(h.get("name", ""))[1])

                # A mapped system domain that publishes nothing is common:
                # HCA, Adventist and Sutter hospitals largely publish on their
                # OWN sites rather than the parent's. So a mapped domain that
                # comes up empty falls through to name-based guessing instead
                # of giving up.
                if domain and not discover_mrf_candidates(domain, timeout=10):
                    print(f"    ... {h['name']}: nothing at {domain}, "
                          f"trying the hospital's own site")
                    domain = None

                if not domain and not is_federal(h["name"], h.get("system", "")):
                    # No mapped system. Try domains derived from the name —
                    # cheap, and verification rejects anything that doesn't
                    # identify as this hospital.
                    # Short timeout: these are speculative. A domain that
                    # doesn't exist should cost a second, not forty. Confirmed
                    # domains are re-queried normally below.
                    for cand in guess_domains(h["name"], h.get("city", "")):
                        if host_cooling(f"https://{cand}/"):
                            continue
                        if discover_mrf_candidates(cand, timeout=6):
                            domain = cand
                            h["domain"] = cand
                            print(f"    ... {h['name']}: found {cand} by name")
                            break
                if domain and host_cooling(f"https://{domain}/"):
                    carried.update(carry_over(h))
                    stats["cooled"] += 1
                    print(f"    · {h['name']}: {domain} cooling down; skipping")
                    return
                if domain:
                    print(f"    ... discovering price file for {h['name']} via {domain}")
                    url = pick_matching_file(
                        h["name"], domain,
                        expected_address=f"{h.get('address','')} "
                                         f"{h.get('city','')} {h.get('zip','')}")
                    # Persist only the base blob path, never the signed token
                    # (the local `url` keeps the token for the fetch below).
                    h["mrf_url"] = base_url(url)
                    if url:
                        h["verified_source"] = True
                    if SOURCE_PAGES.get(domain):
                        h["price_page"] = SOURCE_PAGES[domain]

                # Last resort: the community seed list's bare file URL. Often
                # stale (2022), but when it still resolves it is the file —
                # verify_file_belongs below still has to accept it.
                if not url:
                    cand = seed_url(h.get("ccn", ""))
                    if cand and not host_cooling(cand):
                        try:
                            be_polite(cand)
                            probe_r = SESSION.head(cand, headers=UA, timeout=10,
                                                   allow_redirects=True)
                            if probe_r.status_code == 405:
                                probe_r = SESSION.get(cand, headers=UA, timeout=10,
                                                      stream=True)
                                probe_r.close()
                            if probe_r.ok:
                                url = cand
                                h["mrf_url"] = base_url(url)
                                h["verified_source"] = False
                                print(f"    ... {h['name']}: trying seed-list URL "
                                      f"{host_of(cand)}")
                        except requests.RequestException:
                            pass

            if not url:
                stats["no_mrf"] += 1
                why = ("no website could be determined for this hospital"
                       if not domain else
                       f"nothing published at {domain}/cms-hpt.txt")
                record(h, STATUS_NO_FILE, why)
                checkpoint()
                print(f"    - {h['name']}: no price file found")
                return

            if not h.get("verified_source"):
                ok, why = verify_file_belongs(h["name"], url)
                if not ok:
                    stats["wrong_file"] += 1
                    record(h, STATUS_WRONG_FILE, why, url=url)
                    print(f"    ✗ {h['name']}: REJECTED — {why}")
                    h["mrf_url"] = None
                    return

            with lock:
                url_users.setdefault(base_url(url), []).append(h["name"])
                for u in list(url_users):
                    if base_url(u) == base_url(url) and u != base_url(url):
                        url_users[base_url(url)].extend(url_users.pop(u))
            h["source_url"] = base_url(url)   # never persist a signed SAS URL
            try:
                cb = base_url(url)   # run-local cache keyed by blob path
                if cb in cache:
                    rows = filter_to_location(
                        [{**r, "hospital_id": h["id"]} for r in cache[cb]], h["name"])
                    print(f"    ✓ {h['name']}: {len(rows)} rows "
                          f"(reused, same file as {url_users[cb][0]})")
                    # The first hospital through this URL wrote its catalogue
                    # under its own id; a shared multi-facility file must also
                    # give every other facility its own searchable catalogue.
                    if CATALOGUE_DIR is not None:
                        try:
                            src_cat = None
                            for cid in cat_run_urls.get(cb, []):
                                cand = CATALOGUE_DIR / f"{cid}.json"
                                if cand.exists():
                                    src_cat = cand
                                    break
                            if src_cat:
                                dst = CATALOGUE_DIR / (re.sub(
                                    r"[^A-Za-z0-9_.-]", "_", h["id"]) + ".json")
                                if dst != src_cat:
                                    dst.write_bytes(src_cat.read_bytes())
                                    print(f"      catalogue copied to {dst.name} "
                                          f"(shared file)")
                        except OSError as e:
                            print(f"      catalogue copy failed: {e}")
                elif (existing and not args.refresh_all
                      and file_unchanged(url, http_cache)):
                    # Server confirmed the file is byte-identical to last time.
                    rows = list(existing.values())
                    stats["unchanged"] = stats.get("unchanged", 0) + 1
                    print(f"    = {h['name']}: file unchanged since last run, "
                          f"reusing {len(rows)} records")
                    carried.update(existing)
                    record(h, STATUS_OK, "unchanged since last run",
                           rows=len(rows), url=cb, reparsed=False)
                    checkpoint()
                    return
                else:
                    be_polite(url)
                    rows = extract_prices(h["id"], url)
                    remember_file(url, http_cache)
                    cache[cb] = rows
                    rows = filter_to_location(rows, h["name"])
                    print(f"    ✓ {h['name']}: {len(rows)} matching rows")
                    with lock:
                        cat_run_urls.setdefault(cb, []).append(
                            re.sub(r"[^A-Za-z0-9_.-]", "_", h["id"]))
                with lock:
                    all_rows.extend(rows)
                    stats["found"] += 1
                # Pull parse metadata from the raw (pre-filter) extraction.
                raw = cache.get(cb) or []
                meta = next((r["_meta"] for r in raw
                             if isinstance(r, dict) and r.get("_meta")), {})
                cat_n = meta.get("catalogued", 0)
                # Real curated matches exclude the empty-procedure carrier
                # record (which only transports _meta); counting it as a match
                # was what made CDM-only files look like ok/1-row.
                real_rows = [r for r in rows
                             if isinstance(r, dict) and r.get("procedure")]
                # A file that verifiably belongs to this hospital but yields no
                # standard code types at all (only internal CDM/chargemaster
                # codes: no CPT/HCPCS/DRG/APC) has nothing cross-hospital
                # comparable. Classify unmatched_format rather than a misleading
                # ok/empty. std_types_seen empty + nothing catalogued + no
                # curated row is the signal, regardless of scanned count.
                if (not real_rows and not cat_n
                        and not meta.get("std_types_seen")):
                    stats["unmatched_format"] = stats.get("unmatched_format", 0) + 1
                    scanned_n = meta.get("scanned", 0)
                    record(h, STATUS_UNMATCHED_FORMAT,
                           f"file belongs to this hospital but publishes no "
                           f"standard CPT/HCPCS/DRG codes (internal CDM codes "
                           f"only; scanned {scanned_n:,} rows)", rows=0, url=cb)
                    print(f"    ~ {h['name']}: unmatched format (no standard codes)")
                else:
                    record(h, STATUS_OK if real_rows else STATUS_EMPTY,
                           "" if real_rows else "file parsed but held none of our procedures",
                           rows=len(real_rows), url=cb, catalogued=cat_n)
                checkpoint()
            except Exception as e:
                short = str(e).split("(Caused by")[0][:110]
                refused = ("refused" in short.lower() or "timed out" in short.lower()
                           or "max retries" in short.lower())
                if refused:
                    cool_host(url)
                stats["error"] += 1
                record(h, STATUS_UNREACHABLE, short, url=url)
                carried.update(carry_over(h))
                checkpoint()
                print(f"    ! {h['name']}: {short}")
                if refused:
                    print(f"      {host_of(url)} put on a "
                          f"{args.cooldown_days}-day cooldown")


        # Group by host, then run groups concurrently. Hospitals sharing a host
        # stay sequential within their group, so a system like Sharp still sees
        # one request at a time while unrelated systems download in parallel.
        groups: dict[str, list] = {}
        for h in shard:
            key = (h.get("domain")
                   or (h.get("mrf_url", "") or "").split("/")[2:3] or ["_none"])
            key = key if isinstance(key, str) else key[0]
            groups.setdefault(key, []).append(h)

        def run_group(hs):
            for h in hs:
                try:
                    handle(h)
                except Exception as e:
                    with lock:
                        stats["error"] += 1
                    print(f"    ! {h['name']}: unexpected {type(e).__name__}: {e}")

        workers = max(1, min(args.workers, len(groups)))
        print(f"[prices] {len(groups)} host group(s), {workers} concurrent")
        if workers == 1:
            for hs in groups.values():
                run_group(hs)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(run_group, groups.values()))

        # Shared-file disclosure
        shared = {u: names for u, names in url_users.items() if len(names) > 1}
        if shared:
            print("\n[prices] SHARED FILES — one file serves several facilities:")
            for u, names in shared.items():
                print(f"    {u.split('/')[-1][:60]}")
                for n in names:
                    print(f"        - {n}")
        shared_ids = {h["id"] for h in shard
                      for u in shared if h.get("source_url") == u}

        merged = consolidate(all_rows)
        for rec in merged.values():
            rec["shared_source"] = rec["hospital_id"] in shared_ids
        merged.update(carried)          # data for hospitals skipped as fresh

        # Anything collected on an earlier run for a hospital we did NOT touch
        # this time must survive. Without this, a targeted run (--only, or a
        # single shard) silently wipes every other hospital's prices.
        touched = {h["id"] for h in run_scope}
        preserved = 0
        for key, rec in prev_prices.items():
            if rec.get("hospital_id") in touched:
                continue                # rescanned; the new records replace it
            if key not in merged:
                merged[key] = rec
                preserved += 1
        if preserved:
            untouched = {r.get("hospital_id") for r in prev_prices.values()} - touched
            print(f"[prices] preserved {preserved} record(s) for "
                  f"{len(untouched)} hospital(s) outside this run")

        price_path.write_text(json.dumps(merged, indent=1))
        status_path.write_text(json.dumps(status, indent=1))
        (DATA / "host-cooldowns.json").write_text(json.dumps(cooldowns, indent=1))
        (DATA / "file-cache.json").write_text(json.dumps(http_cache, indent=1))
        reg_path.write_text(json.dumps(hospitals, indent=1))

        print(f"\n[prices] {stats}")
        print(f"[prices] {len(merged)} total price records "
              f"({len(carried)} carried over from earlier runs)")

        needs_attention = [s for s in status.values()
                           if s["status"] not in (STATUS_OK, STATUS_EXEMPT)
                           and s.get("rule_applies")]
        if needs_attention:
            print(f"\n[prices] {len(needs_attention)} hospital(s) subject to the rule "
                  f"have no usable price file:")
            for s in sorted(needs_attention, key=lambda x: -x.get("consecutive_failures", 0)):
                print(f"    {s['name']}")
                print(f"        status: {s['status']} — {s['detail'][:80]}")
                print(f"        attempts: {s['attempts']}, "
                      f"consecutive failures: {s['consecutive_failures']}, "
                      f"last checked {s['last_attempt']}")
            print("\n    Hospitals subject to 45 CFR 180 must publish a "
                  "machine-readable file.\n    Complaints can be submitted to CMS "
                  "(anonymously if preferred) via\n    "
                  "https://www.cms.gov/priorities/key-initiatives/hospital-price-transparency")
        print(f"[prices] wrote {price_path}")


if __name__ == "__main__":
    main()
