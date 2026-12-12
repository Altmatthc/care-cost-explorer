"""Probe multi-state system manifests for the clusters found in the survey,
so each state's cheat sheet can say RECOVERABLE vs DEAD-END instead of
guessing. Uses build_data's own session/UA helpers and its manifest decoder.

RATE LIMITED on purpose: probing 21 HCA subdomains back-to-back tripped a
Vercel security checkpoint (HTTP 429 with an HTML body), which made every HCA
domain look manifest-less including hcafloridahealthcare.com, a manifest we
KNOW works. A 429/HTML response is "blocked", never "no manifest".

Writes logs/manifest-probe.json. Read-only against the network.
"""
import json, re, sys, time

sys.path.insert(0, 'scripts')
import build_data as b

DELAY = 6.0   # seconds between requests; HCA blocks a fast burst

# HCA is deliberately EXCLUDED here: it is currently rate-limiting us and
# needs a long cooldown. Probe it separately, one domain at a time.
CANDIDATES = {
    'ascension': ['ascension.org', 'healthcare.ascension.org'],
    'adventist': ['adventisthealth.org', 'adventhealth.com'],
    'iuhealth': ['iuhealth.org'],
    'uhhospitals': ['uhhospitals.org'],
    'spectrum': ['spectrumhealth.org', 'corewellhealth.org'],
    'umms': ['umms.org'],
    'mercyone': ['mercyone.org'],
    'baptisthealth': ['baptisthealth.net', 'baptisthealth.com'],
    'beaumont': ['beaumont.org'],
    'centracare': ['centracare.com'],
    'keck': ['keckmedicine.org'],
    'geisinger': ['geisinger.org'],
    'sparrow': ['sparrow.org', 'uofmhealthsparrow.org'],
    'hartford': ['hartfordhealthcare.org'],
    'dignity': ['dignityhealth.org', 'commonspirit.org'],
    'northside': ['northside.com'],
    'valleyhealth': ['valleyhealthlink.com'],
}


def classify(dom):
    """Return (n_mrf_urls, verdict). Distinguishes BLOCKED from NO MANIFEST."""
    try:
        r = b.SESSION.get(f'https://{dom}/cms-hpt.txt', timeout=30)
    except Exception as e:
        return 0, f'FETCH ERROR: {type(e).__name__}: {str(e)[:70]}'
    ctype = (r.headers.get('content-type') or '').lower()
    if r.status_code in (401, 403, 429) or 'html' in ctype:
        return 0, f'BLOCKED/HTML (HTTP {r.status_code}, {ctype[:30]}) — retry later'
    if r.status_code != 200:
        return 0, f'HTTP {r.status_code}'
    if not r.content:
        return 0, 'HTTP 200 but EMPTY body — try a per-state subdomain'
    try:
        urls = b.discover_mrf_candidates(dom) or []
    except Exception as e:
        return 0, f'PARSE ERROR: {type(e).__name__}: {str(e)[:70]}'
    if urls:
        return len(urls), 'MANIFEST OK'
    t = b._manifest_text(r)
    allu = re.findall(r'https?://[^\s"\'<>]+', t)
    if allu:
        return 0, (f'manifest has {len(allu)} urls but none .csv/.json '
                   f'(portal/aspx/box dead-end?)')
    return 0, 'no MRF urls in body'


results = {}
for system, domains in CANDIDATES.items():
    for dom in domains:
        n, verdict = classify(dom)
        results[dom] = {'system': system, 'domain': dom,
                        'mrf_urls': n, 'verdict': verdict}
        print(f'{n:5d}  {dom:34} {verdict}', flush=True)
        time.sleep(DELAY)

json.dump(results, open('logs/manifest-probe.json', 'w'), indent=1)
live = {d: r for d, r in results.items() if r['mrf_urls'] > 0}
blocked = {d: r for d, r in results.items() if 'BLOCKED' in r['verdict']}
print(f'\n=== {len(live)} serve a usable manifest; {len(blocked)} blocked ===')
for d, r in sorted(live.items(), key=lambda kv: -kv[1]['mrf_urls']):
    print(f'  {r["mrf_urls"]:5d}  {d}')
print('\nwrote logs/manifest-probe.json')
