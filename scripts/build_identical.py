"""Classify identical-price clusters honestly, for the view's data file.

Three classes, because conflating them would either accuse innocent systems or
bury the real finding:

  system    every member shares one operator (same domain root, or one name
            stem, or a shared ownership brand). A single chargemaster across a
            system. NOT wrongdoing — but it does mean the published price is
            not facility-specific, which patients are entitled to know.

  mixed     members span operators but at least two share one. Partly a shared
            chargemaster, partly unexplained.

  unrelated every member is a different operator. Independent hospitals, often
            different ownership types (proprietary / government / non-profit),
            publishing byte-identical prices for every procedure. This is the
            finding: the numbers cannot all be facility-specific.

Writes data/identical-lists.json for the site. Keyed by cluster, with member
names/cities so the UI never needs the 3 MB region files.
"""
import json
import pathlib
import re
from collections import Counter

DATA = pathlib.Path("data")
reg = json.load(open(DATA / "regions.json"))
g = reg["regions"] if "regions" in reg else reg
codes = [c for c in g if c != "san-diego"]

STOP = {"hospital", "medical", "center", "centre", "health", "healthcare",
        "regional", "memorial", "community", "the", "of", "at", "and", "inc",
        "county", "district", "general", "saint", "st"}


def dom_root(dom):
    if not dom:
        return ""
    d = dom.lower().split("/")[0]
    d = re.sub(r"^(www|healthy|my)\.", "", d)
    parts = d.split(".")
    base = parts[-2] if len(parts) >= 2 else d
    return base


def name_tokens(name):
    toks = [t for t in re.split(r"[^a-z0-9]+", (name or "").lower()) if t]
    return [t for t in toks if t not in STOP and len(t) > 2]


def same_operator(a, b):
    """Two hospitals plausibly one operator."""
    ra, rb = dom_root(a.get("domain")), dom_root(b.get("domain"))
    if ra and rb:
        if ra == rb or ra.startswith(rb) or rb.startswith(ra):
            return True
    ta, tb = name_tokens(a.get("name")), name_tokens(b.get("name"))
    # a shared distinctive leading token ("aultman", "ssm", "cook", "osf")
    if ta and tb and ta[0] == tb[0]:
        return True
    return False


def operator_known(h):
    """Do we know who runs this hospital?

    A name alone is not enough: 'Bartow Regional Medical Center' shares no
    token with 'Mease Countryside Hospital', yet both are BayCare — the first
    simply has no domain recorded. Only a domain settles the operator, so a
    missing one means unknown.
    """
    return bool(dom_root(h.get("domain")))


clusters = []
hosp = {}
for code in codes:
    p = DATA / f"{code}.json"
    hp = DATA / f"{code}-hospitals.json"
    if not p.exists():
        continue
    if hp.exists():
        for h in json.load(open(hp)):
            hosp[h["id"]] = h
    d = json.load(open(p))
    nproc: dict[frozenset, int] = {}
    for proc, byh in (d.get("prices") or {}).items():
        for hid, rec in byh.items():
            ids = rec.get("identical_to")
            if not ids:
                continue
            key = frozenset([hid, *ids])
            # count each procedure once per cluster, not once per member
            nproc[key] = nproc.get(key, 0) + 1
    for key, hits in nproc.items():
        clusters.append((code, key, hits // max(1, len(key))))

out = []
kinds = Counter()
for code, key, nprocs in clusters:
    members = [hosp[h] for h in sorted(key) if h in hosp]
    if len(members) < 2:
        continue
    # pairwise operator links
    links = sum(1 for i in range(len(members)) for j in range(i + 1, len(members))
                if same_operator(members[i], members[j]))
    total_pairs = len(members) * (len(members) - 1) // 2
    # A hospital with no domain AND no usable name tokens tells us nothing about
    # its operator. Absence of evidence is not evidence of independence, so such
    # a cluster is never promoted to the strongest claim ("unrelated").
    unknown = sum(1 for m in members if not operator_known(m))
    if links == total_pairs:
        kind = "system"
    elif links == 0 and not unknown:
        kind = "unrelated"
    else:
        kind = "mixed"
    kinds[kind] += 1
    owners = sorted({(m.get("ownership") or "").split(" - ")[0] for m in members if m.get("ownership")})
    out.append({
        "region": code,
        "kind": kind,
        "n": len(members),
        "procedures": nprocs,
        "owner_types": owners,
        "unknown_operator": unknown,
        "domains": sorted({dom_root(m.get("domain")) for m in members if m.get("domain")}),
        "members": [{"name": m.get("name"), "city": m.get("city"),
                     "state": m.get("state"), "ownership": m.get("ownership"),
                     "domain": m.get("domain")}
                    for m in members],
    })

out.sort(key=lambda r: ({"unrelated": 0, "mixed": 1, "system": 2}[r["kind"]],
                        -r["procedures"], -r["n"]))
print("cluster classes:", dict(kinds))
print(f"total clusters: {len(out)}, hospitals: {sum(r['n'] for r in out)}")
print()
for r in out[:8]:
    print(f"  {r['kind']:<10} {r['region']} n={r['n']:<3} owners={r['owner_types']}")
    for m in r["members"][:4]:
        print(f"       - {m['name']} ({m['city']})")

payload = {"updated": json.load(open(DATA / "compare.json"))["updated"],
           "counts": dict(kinds), "clusters": out}
(DATA / "identical-lists.json").write_text(json.dumps(payload, separators=(",", ":")),
                                            encoding="utf-8")
print()
print(f"wrote data/identical-lists.json "
      f"({(DATA / 'identical-lists.json').stat().st_size/1024:.1f} KB)")
