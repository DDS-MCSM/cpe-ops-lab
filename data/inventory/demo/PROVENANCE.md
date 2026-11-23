# PROVENANCE — data/inventory/demo/titles_demo.csv

- **Font**: https://github.com/ubisoft/vulnmine/blob/master/data/csv/v_GS_ADD_REMOVE_PROGRAMS.csv
- **URL de descarrega**: https://raw.githubusercontent.com/ubisoft/vulnmine/master/data/csv/v_GS_ADD_REMOVE_PROGRAMS.csv
- **SHA-256 del fitxer font**: `6293b91fa4ba63ca26c1aa0a8f22882431f5fefefb3d8f6fb97fec1e3e215d4b`
- **Data de descarrega**: 2026-09-09T00:00:00Z
- **Files llegides**: 75757
- **Univers (titols unics despres de deduplicar)**: 10671
- **Seed**: 42
- **N mostrejat**: 175
- **Metode**: Ubisoft's vulnmine repository (Apache-2.0, public) ships this file as a worked example of a real Microsoft SCCM 'Add/Remove Programs' inventory export (v_GS_ADD_REMOVE_PROGRAMS view: ResourceID | GroupID | RevisionID | AgentID | TimeStamp | DisplayName0 | InstallDate0 | ProdID0 | Publisher0 | Version0), UTF-16 encoded, pipe-delimited. Parsed with Python's csv module (delimiter='|'); for each row, title = '<DisplayName0> <Version0>' (or just DisplayName0 when it already ends with the version string, avoiding duplication), deduplicated by exact title text (same install appears once per machine/ResourceID in the source). random.Random(42).sample(n=175) over the deduplicated universe. This mirrors exactly the shape of the project's own baseline data (rawPC/rawTFM SCCM exports) and of F-17's decision to keep titles as the raw concatenation the source gives, not a cleaned one.

## Cap dada personal ni de client

- Public open-source repository (github.com/ubisoft/vulnmine, Apache-2.0); sample inventory data the project ships for its own tests/demos, not a real client or personal machine inventory.
- Superseded an earlier attempt sampling from Debian's Packages index: that resolved 0/175 titles 'for free' at L0 (Debian package names are mostly outside NVD's CPE coverage). This source is a genuine SCCM export of named, versioned commercial/OSS software, closer to what L0 actually resolves for free in production (see data/benchmarks/2026-09-01-per-origin-pc/).
- The raw source CSV (~23MB) is not committed; only the derived sample and this PROVENANCE.md are.

## Reproduir

Cap script es guarda al repo (extraccio d'un sol us); el metode exacte
es la frase de dalt. Per repetir-ho a ma:

```
curl -sSL -o v_GS_ADD_REMOVE_PROGRAMS.csv \
  https://raw.githubusercontent.com/ubisoft/vulnmine/master/data/csv/v_GS_ADD_REMOVE_PROGRAMS.csv
python - <<'PY'
import csv, random
text = open('v_GS_ADD_REMOVE_PROGRAMS.csv', 'rb').read().decode('utf-16')
reader = csv.reader(text.splitlines(), delimiter='|', quotechar='"')
header = [h.strip() for h in next(reader)]
idx = {h: i for i, h in enumerate(header)}
di, vi = idx['DisplayName0'], idx['Version0']
seen, unique = set(), []
for row in reader:
    if len(row) <= max(di, vi):
        continue
    name, ver = row[di].strip(), row[vi].strip()
    if not name:
        continue
    title = f'{name} {ver}' if (ver and not name.endswith(ver)) else name
    if title not in seen:
        seen.add(title)
        unique.append(title)
sample = sorted(random.Random(42).sample(unique, 175))
w = csv.writer(open('titles_demo.csv', 'w', newline='', encoding='utf-8'))
w.writerow(['title'])
[w.writerow([t]) for t in sample]
PY
```
