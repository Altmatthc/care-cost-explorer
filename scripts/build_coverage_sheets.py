"""Build per-state coverage cheat sheets for recovery passes.

Writes coverage/<st>.md per region plus coverage/README.md (national index).
Each sheet carries, for the non-ok hospitals:
  - status mix + coherence snapshot
  - clusters by SYSTEM and by the domain actually probed, with a verdict from
    logs/manifest-probe.json where we have one
  - the detail string (which reveals wrong-domain lookups)
  - copy-paste retry commands with real CCN ids

Read-only against data/. Regenerate any time; the output is gitignored.
"""
import json, os, collections, pathlib, datetime

DATA = pathlib.Path('data')
OUT = pathlib.Path('coverage')
OUT.mkdir(exist_ok=True)

try:
    PROBE = json.load(open('logs/manifest-probe.json'))
except Exception:
    PROBE = {}

# Post-merger / correct manifest host for a stale registry domain. Sourced
# from the live probe: the old domain 403s or 404s, the parent serves a real
# multi-facility manifest.
PARENT = {
    'ascension.org': 'healthcare.ascension.org',
    'providence.org': 'healthcare.ascension.org',
    'spectrumhealth.org': 'corewellhealth.org',
    'beaumont.org': 'corewellhealth.org',
    'sparrow.org': 'uofmhealthsparrow.org',
    'dignityhealth.org': 'commonspirit.org',
}

TERMINAL = {'ok', 'exempt'}

# Brand prefixes used to group hospitals that share a chain name but have no
# resolved domain. NOT the `system` field — that holds the CMS OWNERSHIP TYPE
# ("Voluntary Non-Profit - Private"), which lumps unrelated hospitals together
# and splits one chain across several values.
BRANDS = [
    'ascension', 'adventhealth', 'adventist health', 'baptist health',
    'mercyone', 'mercy health', 'corewell', 'spectrum health', 'beaumont',
    'sparrow', 'dignity health', 'commonspirit', 'chi ', 'uh ', 'university hospitals',
    'iu health', 'indiana university health', 'geisinger', 'northside',
    'keck', 'hca ', 'tristar', 'centracare', 'hartford healthcare',
    'valley health', 'umms', 'university of maryland', 'providence',
    'trinity health', 'bon secours', 'atrium health', 'novant',
    'prisma health', 'wellstar', 'piedmont', 'sutter', 'kaiser',
    'intermountain', 'banner', 'ssm health', 'avera', 'sanford',
    'allina', 'essentia', 'marshfield', 'aurora', 'froedtert',
    'ochsner', 'lcmc', 'tenet', 'steward', 'lifepoint', 'quorum',
]


def brand_of(name):
    n = (name or '').lower()
    for b in BRANDS:
        if b in n:
            return b.strip().title()
    return None


# Brand -> manifest host confirmed live by scripts/probe_manifests.py. Lets a
# cluster with NO resolved domain still report a live manifest.
BRAND_MANIFEST = {
    'ascension': 'healthcare.ascension.org',
    'corewell': 'corewellhealth.org',
    'spectrum health': 'corewellhealth.org',
    'beaumont': 'corewellhealth.org',
    'sparrow': 'uofmhealthsparrow.org',
    'dignity health': 'commonspirit.org',
    'commonspirit': 'commonspirit.org',
    'mercyone': 'mercyone.org',
    'baptist health': 'baptisthealth.net',
    'university hospitals': 'uhhospitals.org',
    'geisinger': 'geisinger.org',
    'northside': 'northside.com',
    'keck': 'keckmedicine.org',
}


def load(p, default):
    try:
        return json.load(open(p, encoding='utf-8'))
    except Exception:
        return default


def verdict_for(dom):
    """Probed verdict for a domain, following a known parent rename."""
    for d in (dom, PARENT.get(dom)):
        if d and d in PROBE:
            p = PROBE[d]
            if p['mrf_urls'] > 0:
                tag = 'MANIFEST LIVE' if d == dom else f'via parent `{d}`'
                return f'**{tag}** — {p["mrf_urls"]} facilities listed'
            return f'{p["verdict"]}'
    if dom in PARENT:
        return f'try parent `{PARENT[dom]}` (not probed yet)'
    return '_not probed_'


index = []
for path in sorted(DATA.glob('*-status.json')):
    region = path.name[:-len('-status.json')]
    st = load(path, {})
    if not st:
        continue
    hosp = {h['id']: h for h in load(DATA / f'{region}-hospitals.json', [])}
    counts = collections.Counter(v.get('status') for v in st.values())
    ok = counts.get('ok', 0)
    total = len(st)

    pend = {hid: v for hid, v in st.items()
            if v.get('status') not in TERMINAL}

    # Cluster by resolved DOMAIN first (that's what the manifest probe keys
    # on), falling back to brand name for hospitals with no domain — those are
    # the ones a DOMAIN_HINTS entry would rescue.
    groups = collections.defaultdict(list)
    for hid, v in pend.items():
        h = hosp.get(hid, {})
        dom = (h.get('domain') or '').strip().lower()
        if dom:
            key = dom
        else:
            b = brand_of(h.get('name'))
            key = f'(no domain) {b}' if b else '(no domain resolved)'
        groups[key].append((hid, v, h))

    recoverable = 0
    lines = [f'# {region.upper()} — coverage sheet',
             '',
             f'_Generated {datetime.date.today()} from `data/{region}-status.json`. '
             f'Regenerate with `.venv/Scripts/python.exe scripts/build_coverage_sheets.py`._',
             '',
             f'**{ok}/{total} hospitals published ({round(100*ok/total)}%)** · '
             f'{len(pend)} pending',
             '',
             '| status | n |', '|---|---|']
    for s, n in counts.most_common():
        lines.append(f'| {s} | {n} |')
    lines += ['', '## Clusters (highest yield first)', '']

    # Rank clusters by ACTIONABILITY, not raw size: a confirmed-live manifest
    # first, then unprobed/blocked domains, and the big "no domain resolved"
    # bucket LAST — it is the hardest work (per-hospital discovery), not the
    # highest yield, so leading with it buries the easy wins.
    def rank(kv):
        key, items = kv
        doms = collections.Counter(
            (h.get('domain') or '').lower() for _, _, h in items)
        dom = doms.most_common(1)[0][0] or '(none)'
        pd = dom
        if dom == '(none)':
            b = brand_of(items[0][2].get('name')) or ''
            pd = BRAND_MANIFEST.get(b.lower(), dom)
        v = verdict_for(pd)
        if 'LIVE' in v or 'via parent' in v:
            tier = 0
        elif key == '(no domain resolved)':
            tier = 3
        elif dom == '(none)':
            tier = 2
        else:
            tier = 1
        return (tier, -len(items))

    big = sorted(groups.items(), key=rank)
    for key, items in big:
        if len(items) < 2:
            continue
        doms = collections.Counter(
            (h.get('domain') or '').lower() for _, _, h in items)
        dom = doms.most_common(1)[0][0] or '(none)'
        # Brand-only cluster: resolve the verdict from the brand's known
        # manifest host so a no-domain Ascension group still shows LIVE.
        probe_dom = dom
        if dom == '(none)':
            b = brand_of(items[0][2].get('name')) or ''
            probe_dom = BRAND_MANIFEST.get(b.lower(), dom)
        v = verdict_for(probe_dom)
        if 'LIVE' in v or 'via parent' in v:
            recoverable += len(items)
        ids = ','.join(hid for hid, _, _ in items)
        lines += [f'### {key}  ({len(items)} hospitals)',
                  '',
                  f'- registry domain: `{dom}`',
                  f'- manifest: {v}']
        # The detail string often names the WRONG domain being probed.
        details = collections.Counter(
            (vv.get('detail') or '')[:90] for _, vv, _ in items)
        for dt, n in details.most_common(3):
            if dt:
                lines.append(f'- detail ({n}x): `{dt}`')
        lines += ['', '| hospital | city | status | tries |', '|---|---|---|---|']
        for hid, vv, h in sorted(items, key=lambda x: x[2].get('name') or ''):
            lines.append(f'| {(h.get("name") or hid)[:44]} | '
                         f'{h.get("city") or "?"} | {vv.get("status")} | '
                         f'{vv.get("attempts") or 0} |')
        lines += ['', '```bash',
                  f'.venv/Scripts/python.exe scripts/run_state.py {region} prices \\',
                  f'  --only "{ids}" --refresh-all',
                  '```', '']

    solo = [(k, v) for k, v in groups.items() if len(v) == 1]
    nodom = groups.get('(no domain resolved)', [])
    lines += ['## Singles and no-domain', '',
              f'- {len(solo)} single-hospital groups (per-hospital discovery)',
              f'- {len(nodom)} hospitals with no domain resolved '
              f'(third-pass / genuinely file-less)', '']

    (OUT / f'{region}.md').write_text('\n'.join(lines), encoding='utf-8')
    index.append({'region': region, 'ok': ok, 'total': total,
                  'pct': round(100 * ok / total), 'pending': len(pend),
                  'recoverable': recoverable})

index.sort(key=lambda r: -r['recoverable'])
idx = ['# Coverage sheets — national index', '',
       f'_Generated {datetime.date.today()}._', '',
       '`recoverable` = hospitals in a cluster whose system manifest is '
       'CONFIRMED LIVE by `scripts/probe_manifests.py`. Work these first.', '',
       '| region | published | % | pending | recoverable |', '|---|---|---|---|---|']
for r in index:
    idx.append(f'| [{r["region"]}]({r["region"]}.md) | {r["ok"]}/{r["total"]} | '
               f'{r["pct"]}% | {r["pending"]} | **{r["recoverable"]}** |')
tot_ok = sum(r['ok'] for r in index)
tot = sum(r['total'] for r in index)
idx += ['', f'**National: {tot_ok}/{tot} ({round(100*tot_ok/tot)}%)** · '
        f'{sum(r["recoverable"] for r in index)} hospitals in confirmed-live clusters', '']
(OUT / 'README.md').write_text('\n'.join(idx), encoding='utf-8')

print(f'wrote {len(index)} sheets + README to coverage/')
print(f'national: {tot_ok}/{tot} ({round(100*tot_ok/tot)}%)')
print(f'confirmed-recoverable: {sum(r["recoverable"] for r in index)}')
print('\ntop regions by recoverable:')
for r in index[:12]:
    print(f'  {r["region"]:10} {r["ok"]:4d}/{r["total"]:<5d} {r["pct"]:3d}%  '
          f'pending={r["pending"]:4d}  recoverable={r["recoverable"]}')
