# Data licence

The contents of `data/` — the compiled hospital price database, price history,
scan status and derived comparisons — are made available under
**Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International
(CC BY-NC-SA 4.0)**.

Full text: https://creativecommons.org/licenses/by-nc-sa/4.0/legalcode
Summary: https://creativecommons.org/licenses/by-nc-sa/4.0/

## In plain terms

You may **share** and **adapt** this data, provided you:

- **Attribute** — credit this project and link back to it
- **Non-commercial** — not for commercial advantage or monetary compensation
- **Share alike** — publish adaptations under the same licence

Commercial use is available by agreement; see LICENSING.md.

## An honest note on what this covers

Individual prices are **facts**, and facts are not copyrightable in the United
States (*Feist Publications v. Rural Telephone Service*, 499 U.S. 340 (1991)).
Every price here comes from a file a hospital is federally required to publish.
Anyone may download those same files and extract the same numbers, and this
licence does not — and could not — prevent that.

What the licence applies to is the **compilation**: the selection of
procedures, the normalisation of payer names, the verification that each file
belongs to the hospital it claims, and the assembled structure. That is a thin
right. This notice does not pretend otherwise.

The genuinely distinctive part is `data/*-history.csv`. Hospitals overwrite
their files in place; no public archive of past versions exists. A record of
what a price *used to be* cannot be reconstructed after the fact by anyone,
under any licence. That protection comes from having recorded it, not from
this document.

## Source data

Underlying sources are public and carry their own terms. Nothing here
restricts your right to obtain them directly:

- Hospital machine-readable files — published under 45 CFR Part 180
- CMS Provider Data Catalog — US Government, public domain
- US Census Bureau geocoder — US Government, public domain
- `data/mrf-seeds.csv` — derived from TPAFS `transparency-data`
  (https://github.com/TPAFS/transparency-data, Apache License 2.0): a slimmed
  CCN → hospital-domain/file-URL seed list used only to point discovery at the
  right website. Every file found through it is still verified against the
  hospital's identity before use.
- `data/us-states-paths.json` — state outline geometry for the map view,
  extracted from "Blank US Map (states only).svg" by Heitordp on Wikimedia
  Commons (https://commons.wikimedia.org/wiki/File:Blank_US_Map_(states_only).svg),
  released under **CC0 1.0 Universal** (public domain dedication). Albers
  projection, itself derived from US Census Bureau cartographic boundaries.
  No attribution is required under CC0; it is credited here because knowing
  the provenance of a map matters.
