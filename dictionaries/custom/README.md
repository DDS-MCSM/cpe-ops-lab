# Custom dictionaries (JSON Lines)

One file per origin, one entry per line (`ARCHITECTURE.md` §6.6, schema in
`lib/schemas/custom_dictionary.schema.json`). The first four keys of every
entry (`cpeName, cpeNameId, title, deprecated`) are exactly the official
snapshot's record shape, so `cpeops.dictionaries` builds the lookup layer
with the same `LocalDictionary.from_entries` machinery as the NVD.

| File | Layer | Tracked |
|---|---|---|
| `motherhacker.jsonl` | MotherHacker community (R&D, open-source) | yes |
| `template.jsonl` | one example entry, never loaded by the default config | yes |
| `<client>.jsonl` | HDATA — real client material | **no** (gitignored; keep them outside the repo, see `config/providers.example.yml → index.custom`) |

Write authority (`templates/states.yml`): only `cpeops ingest` writes these
files — from records in state `VALIDATED`, or once via
`cpeops ingest --migrate-nie` from the legacy NIE CSV
(`data/dictionaries/motherhacker.csv`, kept readable during the transition).
Never edit a `.jsonl` by hand: `cpeops audit --integrity` rejects duplicates,
invalid CPEs and unknown keys.
