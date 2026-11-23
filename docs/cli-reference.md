# Referència CLI — `cpeops` (àlies: `cpegen`)

Totes les subcomandes del pipeline CPEgenerator v2 / cpe-ops.

**Un sol espai de noms (D-8, F10.8 pas 4, 2026-09-01)**: tots els
subcomandes — els històrics de `cpegen` inclosos — viuen sota un únic
parser servit pel console script `cpeops`; `cpegen` es manté com a segon
console script apuntant al mateix main, així que `cpegen review` i
`cpeops review` són la mateixa ordre. Invocació: `cpeops <subcomanda>`,
`cpegen <subcomanda>` o `python -m cpeops <subcomanda>` (amb
`pip install -e .`).

## validate

Valida cadenes CPE 2.3 contra la gramàtica ABNF (NISTIR 7695).

```bash
cpegen validate "cpe:2.3:a:vendor:product:1.0:*:*:*:*:*:*:*"
cpegen validate "cpe:2.3:..." "cpe:2.3:..."   # múltiples en una crida
```

## run / agent — retirats (F10.8 pas 5)

El pipeline antic sobre CSV (`cpegen run`) i l'agent tool-use de la Fase 4
(`cpegen agent`, `agent.py`) es van retirar al tancament del cicle 1
(D-4 condició 2): el pipeline de registres els substitueix —
`cpeops batch --input <csv> --origin <nom> --stage l0` per processar i
`cpeops export --results <out.csv>` per obtenir la vista `results.csv`
antiga. `bench` i `escalate` (tooling de mesura F7) conserven el motor
d'extracció internament; `reclassify` i `vulns` segueixen intactes.

## inventory

Inventari de software local (registre Windows / dpkg / rpm).

```bash
cpegen inventory --output data/inventory/inventory.csv
cpegen inventory --keep-noise   # inclou KBs, hotfixes, language packs
```

## vulns

Aplicabilitat CVE per als CPEs validats (NVD CVE API 2.0).

```bash
cpegen vulns --input out/run1/results.csv --output out/run1/vulns.csv
cpegen vulns --input out/run1/results.csv --rules M1,M1A,M1B  # ampliar regles
```

| Flag | Descripció |
|---|---|
| `--input` | `results.csv` d'un run anterior |
| `--output` | CSV de sortida amb CVEs (default `out/vulns.csv`) |
| `--rules` | Regles M a consultar (default `M1,M1A`) |
| `--offline` | Només cache local |
| `--cache` | Ruta de la cache CVE |

## review

Portal web local per a l'anotació humana de cues (Fase A).

```bash
# Ús habitual
cpegen review --queue data/gold/queues/gold-rawTFM_queue.csv --identity <el-teu-nom>

# Amb port custom i diccionaris per a l'alta a diccionari custom
cpegen review --queue queue.csv --identity <el-teu-nom> --port 9000 \
    --motherhacker-dict data/dictionaries/motherhacker.csv \
    --custom-dict-dir data/dictionaries/custom/
```

Obre un servidor HTTP a `127.0.0.1:8765` (stdlib, sense dependències) amb:
spans sobre el títol cru, builder CPE d'11 components amb typeahead oficial,
camp WFN editable (formatted string `cpe:2.3:...`) amb sync bidireccional,
desar esborranys (`Save draft`) i veredictes finals amb històric JSONL,
alta a diccionari custom (MotherHacker o client), i el botó **Advanced
review** (wizard vendor → product → version amb candidats etiquetats per
font: títol / diccionari / llm / web / transform; `POST /api/assist`).

```bash
# Amb el helper LLM del wizard (opcional; mai auto-omple, el notari revalida)
cpegen review --queue queue.csv --identity <el-teu-nom> --assist-provider lmstudio
```

| Flag | Descripció |
|---|---|
| `--queue` | CSV de la cua d'anotació (`cpegen sample` output) |
| `--identity` | Identitat del revisor (obligatori) |
| `--port` | Port del servidor (default 8765) |
| `--output` | CSV separat per als veredictes (default: actualitza la cua in-place) |
| `--assist-provider` | Activa el helper LLM del wizard "Advanced review" (`anthropic`/`openai`/`lmstudio`/`mock`/`replay`); default: off, només helpers locals |
| `--assist-model` | Model per a `--assist-provider` (default del provider si s'omet) |

Variables d'entorn del helper LLM: `CPEGEN_ASSIST_MAX_TOKENS` (default 1500;
els models híbrids que ignoren `CPEGEN_REASONING=off` — vist amb qwen3-8b a
LM Studio — cremen els 300 tokens del benchmark raonant i no retornen JSON),
`CPEGEN_LLM_TIMEOUT` (segons de timeout HTTP per crida, default 120 per a
LM Studio/OpenAI-compat, 60 per a Anthropic; un qwen3-8b local a ~13 tok/s
necessita ~600 per a 1500 tokens), `CPEGEN_MODEL`/`LMSTUDIO_BASE_URL`/
`CPEGEN_REASONING` com a la resta de proveïdors. El wizard demana primer els
helpers locals (resposta immediata) i la proposta LLM s'afegeix quan arriba.
Models híbrids Qwen3 que LM Studio no detecta com a "reasoning-capable"
(rebutgen `reasoning: off` amb 400): el provider `lmstudio` hi afegeix el
soft switch `/no_think` al prompt automàticament després d'aquest rebuig.
| `--terms` | Sidecar del typeahead (default `data/cache/cpe_terms.json.gz`) |
| `--dict` | Snapshot per construir el sidecar automàticament si falta |
| `--motherhacker-dict` | CSV on escriu l'acció "Add to dictionary" per a MotherHacker |
| `--custom-dict-dir` | Directori de CSVs per client |

## reclassify

Reclassifica un `results.csv` existent sense re-extreure (canvis al matcher o diccionari).

```bash
cpegen reclassify --input out/run1/results.csv --output out/run1-reclass \
    --dict data/cache/cpe_dictionary.jsonl.gz

# Amb rangs de versió i capes custom
cpegen reclassify --input out/run1/results.csv --output out/run1-reclass \
    --dict data/cache/cpe_dictionary.jsonl.gz \
    --ranges data/cache/cpe_ranges.jsonl.gz \
    --motherhacker-dict data/dictionaries/motherhacker.csv
```

| Flag | Descripció |
|---|---|
| `--input` | `results.csv` d'un run anterior |
| `--output` | Directori de sortida |
| `--dict` | Snapshot del diccionari |
| `--ranges` | Sidecar de rangs de versió |
| `--motherhacker-dict` | Diccionari MotherHacker (NIE) |
| `--custom-dict` | Diccionari per origen (NIE) |
| `--origin` | Nom de l'origen |
| `--offline` | Sense NVD API |

## escalate

Cascada: re-executa la cua no-M1x amb un model més gran i fusiona.

```bash
cpegen escalate --input out/fast/results.csv --output out/cascade \
    --model qwen3-8b --provider lmstudio \
    --dict data/cache/cpe_dictionary.jsonl.gz
```

| Flag | Descripció |
|---|---|
| `--input` | `results.csv` de la passada ràpida |
| `--output` | Directori de sortida (`results_merged.csv`) |
| `--model` | Model gran (obligatori, e.g. `qwen3-8b`) |
| `--provider` | default `lmstudio` |
| `--dict`, `--offline`, `--cache`, `--limit` | Snapshot local, mode offline, cache NVD, límit de files |

## bench

Benchmark: matriu model × mode d'extracció sobre un gold set (reprendible).

```bash
cpegen bench --input data/gold/cpes_rasa_vpv_1k.csv --output out/bench \
    --models "qwen3-1.7b,qwen3-4b-instruct-2507,qwen3-8b" \
    --modes "single,per-field" \
    --provider lmstudio --no-reasoning --offline
```

| Flag | Descripció |
|---|---|
| `--input` | Gold CSV (default `data/gold/cpes_rasa_vpv_1k.csv`) |
| `--output` | Directori (default `out/bench`; un subdir per combo) |
| `--models` | Llista de models separada per comes |
| `--modes` | `single`, `per-field` o ambdós (default `single,per-field`) |
| `--provider` | default `lmstudio` |
| `--no-reasoning` | Envia `{"reasoning": "off"}` |
| `--dict`, `--offline`, `--limit`, `--cache` | Snapshot local, mode offline, límit de files, cache NVD |

## dict

Construeix, inspecciona o exporta el diccionari CPE local.

```bash
# Inspeccionar (per defecte, si el snapshot existeix)
cpegen dict

# Construir des de l'NVD API (reprendible)
cpegen dict --build

# Construir des del KGCS Neo4j local (molt més ràpid)
cpegen dict --build --from-neo4j --neo4j-database kgcs-dv3

# Construir el sidecar de rangs de versió
cpegen dict --build-ranges --neo4j-database kgcs-dv3

# Exportar sidecar del typeahead per a cpegen review
cpegen dict --export-terms

# Materialitzar la taula d'àlies de vendor
cpegen dict --aliases-out data/cache/vendor_aliases.csv
```

| Flag | Descripció |
|---|---|
| `--build` | Descarrega el diccionari CPE complet (NVD API, reprendible) |
| `--from-neo4j` | Construeix des del KGCS local en lloc de l'NVD |
| `--build-ranges` | Construeix sidecar de rangs (PlatformConfiguration, KGCS) |
| `--export-terms` | Genera sidecar compacte per al typeahead de `review` |
| `--snapshot` | Ruta del snapshot (default `data/cache/cpe_dictionary.jsonl.gz`) |
| `--ranges` | Ruta del sidecar de rangs (default `data/cache/cpe_ranges.jsonl.gz`) |
| `--neo4j-database` | Base de dades Neo4j (default `NEO4J_DATABASE` o `neo4j`) |
| `--neo4j-url` | Endpoint Neo4j (default `NEO4J_URL` o `http://localhost:7474`) |
| `--include-inactive` | Inclou rangs amb `configStatus=Inactive` |
| `--aliases-out` | Escriu la taula d'àlies a CSV |
| `--terms` | Ruta del sidecar typeahead (default `data/cache/cpe_terms.json.gz`) |

## Curació SCCM

### curate

Parse + validació ABNF a granel d'un export SCCM (passos 1–2 del pla).

```bash
cpegen curate --input products.csv --output data/curated
```

### tier

Classificació A/B/quarantena i contrast contra el diccionari (passos 3–4).

```bash
cpegen tier --input data/curated/catalog_parsed.csv --output data/curated \
    --dict data/cache/cpe_dictionary.jsonl.gz
```

### split

Splits disjunts per producte: benchmark_gold/test/train (pas 5).

```bash
cpegen split --tier-a data/curated/catalog_tier_a.csv \
    --tier-b data/curated/catalog_tier_b.csv \
    --output data/curated --seed 20260804
```

## sample

Mostreig estratificat per a cues d'anotació (WP3).

```bash
cpegen sample --input data/curated/titles_rawTFM.csv \
    --output data/gold/queues/gold-rawTFM_queue.csv \
    --origin rawTFM --dict data/cache/cpe_dictionary.jsonl.gz
```

| Flag | Descripció |
|---|---|
| `--input` | CSV de títols (`cpegen titles` o `inventory`) |
| `--output` | CSV de cua d'anotació |
| `--origin` | Nom de l'origen (`rawTFM`, `rawPC`...) |
| `--seed` | Seed RNG (default 20260813) |
| `--n-random` | Títols aleatoris (default 70) |
| `--n-hard` | Títols durs (default 30) |
| `--dict` | Snapshot per a la pre-anotació (suggeriment, mai resposta) |

## titles

Extracció de títols únics des d'un export SCCM cru (prep per al run massiu).

```bash
cpegen titles --input raw_summary.csv --output data/curated/titles_rawTFM.csv \
    --cols "CompanyName,ProductName,ProductVersion"
```

| Flag | Descripció |
|---|---|
| `--input` | CSV export cru |
| `--output` | CSV de títols (un per fila) |
| `--cols` | Columnes que componen el títol (comes) |
| `--version-col` | Columna de versió (afegida si no és dins del títol) |
| `--sep` | Delimitador d'entrada (default `,`) |
| `--keep-noise` | Manté KB/hotfix/language packs |

## `cpeops` — capa operativa (Fase 10, branca `feature/cpe-ops`)

Segon console script, paquet `src/cpeops/` (`ARCHITECTURE.md` §2.2). Les
subcomandes `cpegen` no canvien. Opcions globals: `--root` (repositori:
`templates/`, `lib/schemas/`, `config/`; autodetectat) i `--data` (arrel de
`data/records/`, `data/history.jsonl`, `data/tracker.md`, `dictionaries/custom/`;
per defecte = root). Tota ordre sense res a fer surt amb codi 1 i no escriu res.

### cpeops tracker

```bash
cpeops tracker --add "FortiGate 60F fw 7.2" --origin rawPC        # registre PENDING
cpeops tracker --render [--out data/tracker.md] [--print]          # vista renderitzada
cpeops tracker --set-state <input_id> --to NOT_APPLICABLE \
    --identity <el-teu-nom> --reason inventory_noise                     # transició amb guard
cpeops --data tests/fixtures/cpeops tracker --render --out /tmp/t.md   # sobre la fixture
```

| Flag | Descripció |
|---|---|
| `--add INPUT` | Crea un registre PENDING (`input_id = sha1(clean(input))[:16]`); refusa duplicats |
| `--origin` | Origen de l'input (`rawTFM`, `rawPC`, `<client>`), obligatori amb `--add` |
| `--kind` | `title` (defecte), `vendor_product_version`, `cve` |
| `--render` | Regenera `data/tracker.md` des dels registres (mai editar a mà); 0 registres → error |
| `--set-state ID --to STATE` | Transició via `cpeops.states.guard`; `--actor` (defecte `human`), `--identity`, `--reason` (vocabulari tancat de `templates/states.yml`), `--reopen` |

### cpeops generate

```bash
cpeops generate <input_id> --identity <el-teu-nom> [--provider-config config/providers.yml]
cpeops generate --all-pending --identity <el-teu-nom>
```

Genera una proposta de CPE (F10.6, `docs/session-6b-contract.md` §5–§6) per
a un registre amb `vendor`/`product` resolts. El **cas** es deriva de les
**fonts** dels components (`dict:pair`/`dict:alias`/`dict:dice`/`dict:part`/
`alias` = "DICT_SOURCES"; mai de `match.rule`, mesurat com a poc fiable):

- **Cas A** — parell (vendor, product) conegut, versió nova a l'input:
  determinista, sense model (`generate-a: none`), `wfn.bind` +
  `validate_formatted_string` directe sobre l'entrada del diccionari (I-1).
  Mai RESOLVED (I-2): sempre CANDIDATE o `UNRESOLVED(not_generatable)`.
- **Cas B** — vendor conegut, producte nou: una crida a `tasks.generate-b`
  amb una mostra de productes del vendor (ordenada per similaritat amb el
  títol) i el perfil de separadors dominant.
- **Cas C** — vendor nou: comprova primer si és una variant d'escriptura
  d'un vendor conegut (contenció de spans de tokens, no Dice — mesurat amb
  zero falsos positius sobre el gold); si no, dues crides a `tasks.generate-c`.

Tot candidat passa per `rubric.score` (blocs A–G, `gates.candidate_ok`)
abans d'escriure's a `record.proposal`; només si `candidate_ok` la transició
`PENDING → CANDIDATE` s'executa (`tracker.guard`). Amb
`search.provider: session` (cache-only, F-11) els casos B/C solen quedar-se
a `UNVERIFIED` — rubric G no arriba a 3 sense evidència de cerca importada:
és I-4 funcionant, no un defecte. `--all-pending` processa tots els
registres en PENDING amb vendor/product resolts. Zero registres processats
→ codi 1.

### cpeops ingest

```bash
cpeops ingest --migrate-nie [--csv data/dictionaries/motherhacker.csv] \
    [--out dictionaries/custom/motherhacker.jsonl] [--origin motherhacker] [--force]

cpeops ingest <input_id> [<input_id> ...] --identity <el-teu-nom> --origin rawTFM \
    [--out dictionaries/custom/rawTFM.jsonl] [--official data/cache/cpe_dictionary.jsonl.gz] \
    [--dry-run] [--all-validated]
```

Migració one-shot del CSV NIE al diccionari custom JSONL (§6.6, sense canvis).
Falla —sense escriure res— si el destí existeix (sense `--force`), si el CSV
és buit o si el validador descarta alguna fila.

**Publicació de registres** (F10.6, `docs/session-6b-contract.md` §7): l'única
ordre que escriu PUBLISHED. Ordre fix de 8 passos, tot o res per registre:
refús si l'estat no és VALIDATED → guarda I-13 (`--origin` ha de ser un dels
públics — `rawTFM`/`rawPC`/`rnd` per defecte, `ingest.public_origins` a
`providers.yml` — si no, refús explícit) → refús si el `cpeName` ja existeix
al diccionari custom (o a l'`--official`, si es dona) → construcció de
l'entrada i `append_entry` (validada contra
`lib/schemas/custom_dictionary.schema.json`) → comprovació que l'índex ja
troba el CPE (`Index.has_cpe`) → `Tracker.transition(..., "PUBLISHED",
actor="ingest")` (estampa `published_at`, l'única ordre que ho fa) → **només
llavors**, línia nova a `data/aliases.yml` (es crea al primer ús; format
YAML minimal §6.5). `--dry-run` fa tots els passos de validació i no escriu
res. `--all-validated` processa tots els registres en VALIDATED del root.
Zero `input_id` processats → codi 1.

### cpeops audit

```bash
cpeops audit --integrity [--official] [--config config/providers.yml] [--out report.md]
```

Comprovacions offline (§6.9): registres contra l'esquema i `states.yml`,
CPEs emmagatzemats contra el validador, `history.jsonl` contra la taula de
transicions (i cadena contínua per registre), evidència verificada als
CANDIDATE/VALIDATED/PUBLISHED amb components `agent-*`/`search-heuristic`,
duplicats entre fitxers custom (i contra l'NVD amb `--official`), PUBLISHED no
trobats per l'índex i VALIDATED ja escrits al diccionari (mig-publicats).
Informe markdown a stdout; codi 1 si hi ha cap infractor. Des de la sessió 2
també comprova els **jobs** (`jobs_consistent`): cada fitxer de `data/jobs/`
valida contra `lib/schemas/job.schema.json`, els jobs `running` més vells que
`policy.job_timeout_s` es marquen `failed: timeout` (i s'informa), i cada
`record.enrichment.l2[].job` ha d'apuntar a un job existent del mateix
registre i component, amb l'estat coherent (`done` per a una resposta,
`failed`/`cancelled` per a un error) i el mateix `usage`. Des de F10.6
(S-6b) hi ha quatre xecs més: `alternatives_valid` (cada entrada de
`record.alternatives[]` és un CPE vàlid amb `relation` del vocabulari
tancat, sense duplicar la tripleta primària ni una altra alternativa),
`proposal_consistent` (si `record.cpe` existeix, coincideix amb
`record.proposal.cpe`), `ingest_provenance` (tot registre PUBLISHED té una
entrada al diccionari custom corresponent, amb `cpeName` igual), i
`component_values_raw` (cap valor de component porta caràcters d'escapament
literals — la guarda de F-15: el validador ABNF no ho pot atrapar sol).

### cpeops search

```bash
cpeops search --import hits.json --input-id <input_id> --identity cowork              # grava una cerca de la sessió
cpeops search --import hits.json --input-id <input_id> --identity cowork --engine websearch --capture out/s4c.json
```

**Sessió 4c (`ARCHITECTURE.md` §4.3, decisió 2026-08-25):** la interactiva
(WebSearch / extensió de Chrome / Playwright) cerca amb les seves eines
**fora de L1** i n'importa els resultats. `--import` llegeix una llista JSON
de *hits* `{title, url, snippet, rank?}` (el domini es dedueix amb
`domain_of`), construeix el registre §6.3 amb `query` = l'input del
registre existent (mai una cadena lliure — cal `--input-id`) i
`provider: session:<identity>`, el valida amb `search_record_errors` i
l'escriu a `data/cache/search/<input_id>.json` amb
`FileSearchCache.put` — exactament la mateixa cache que un `enrich --l1`
en viu. Refusa una llista buida, un *hit* sense `url`/`title` i una
identitat que no encaixi amb `[A-Za-z0-9_./-]+`. `--engine` és només
provinença (queda al registre com `engine`, mai part de `provider`).
`--capture F` afegeix el mateix registre a la secció `search` d'una
captura de replay.

| Flag | Descripció |
|---|---|
| `--import HITS_JSON` | Llista JSON de *hits* tal com els ha tornat l'eina de la sessió |
| `--input-id` | Registre existent al qual pertanyen els *hits* (obligatori; mai crea un registre) |
| `--identity` | Qui ha cercat; queda com `provider: session:<identity>` |
| `--engine` | Nom de l'eina (`websearch`, `chrome-extension`, `playwright`…), només provinença |
| `--capture F` | Afegeix el registre a la secció `search` d'aquesta captura |
| `--provider-config` | `providers.yml` d'on llegir `search.cache_dir` / `search.ttl_days` |

`search.provider: session` a `providers.yml` fa que `enrich --l1` i
`batch --stage l1` funcionin **només amb cache**: mai criden cap eina —
un registre sense una cerca importada prèviament dona
`enrichment.l1.status: unavailable`, exactament com un `brave`/`serpapi`
que falla. `_l1_factory` ho avisa un cop per stderr
(`search.provider = session — L1 runs from the on-disk cache only`).

### cpeops enrich

```bash
cpeops enrich --l1 <input_id> --identity <el-teu-nom>                                     # un registre, cerca + hints
cpeops enrich --l1 --all-pending --identity <el-teu-nom>                                  # tots els PENDING/UNRESOLVED/UNVERIFIED
cpeops enrich --l1 <input_id> --identity <el-teu-nom> --capture out/l1-capture.json        # enregistra la cerca
cpeops enrich --l1 <input_id> --identity <el-teu-nom> --replay out/l1-capture.json         # reprodueix offline
cpeops enrich --l2 <input_id> --identity <el-teu-nom> --urls https://keepass.info/        # un registre
cpeops enrich --l2 --all-pending --identity <el-teu-nom>                                  # tots els PENDING/UNRESOLVED
cpeops enrich --l2 <input_id> --identity <el-teu-nom> --provider mock                      # sense model (plumbing)
cpeops enrich --l2 <input_id> --identity <el-teu-nom> --urls U --capture out/l2-capture.json   # enregistra
cpeops enrich --l2 <input_id> --identity <el-teu-nom> --urls U --replay out/l2-capture.json    # reprodueix offline
```

**L1** (`ARCHITECTURE.md` §4.3, sessió 4b, `docs/session-4b-contract.md`):
una **cerca** per registre (mai un model), amb resultat cachejat a
`data/cache/search/<input_id>.json` (§6.3). Dues heurístiques deterministes
sobre els resultats: el **vendor** és el domini registrable del primer
resultat que no és un agregador (`config/aggregators.txt`), passat per la
taula d'àlies de vendor quan n'hi ha; el **product** és l'n-grama (2–4
tokens) més freqüent als títols dels resultats, sense el vendor ni tokens
que semblen versió. Els dos s'escriuen com a `source: search-heuristic`,
`confidence: 0.50` (`thresholds.l1.confidence_cap`) — mai poden resoldre un
registre sols (§4.4) — i només allà on el component és *askable* (mai
sobreescriuen un valor de diccionari, regla o humà). Les URLs que troba
(domini del vendor primer, agregadors al final, `fetch.max_urls`) queden a
`record.enrichment.l1.cache` i alimenten L2 quan es crida sense `--urls`.
Si la cerca falla o torna zero resultats, L1 no escriu res als components
ni a la cache — només `enrichment.l1.status` (`empty` / `unavailable`).

| Flag (L1) | Descripció |
|---|---|
| `--l1` | Etapa L1: cerca + hints (sense crida de model) |
| `<input_id>` / `--all-pending` | Un registre, o tots els PENDING/UNRESOLVED/UNVERIFIED amb vendor/product askable |
| `--identity` | Qui dispara els jobs (`trigger.kind = human`) |
| `--replay F` | `ReplaySearch` sobre una captura (secció `search`, keyed per `input_id`): zero xarxa. La cerca reproduïda es guarda igualment a `search.cache_dir`, perquè `enrichment.l1.cache` apunti a un fitxer real (audit `search_cache_valid`) i L2 hi trobi les URLs — sense això el replay de L2 seria només-input i el `prompt_sha1` no coincidiria amb el viu |
| `--capture F` | Escriu la cerca a la secció `search` de la captura (el mateix fitxer que `--l2 --capture`): una captura amb `search` + `fetch` + `answers` reprodueix L1 i L2 sencers amb `--replay` |
| `--provider-config` | `providers.yml` alternatiu — llegeix `search.provider` (`brave` \| `serpapi` \| `session` \| `replay` \| `none`), `search.api_key_env` (la clau només a l'entorn, mai al fitxer), `search.cache_dir`, `search.ttl_days` |

Sortida: una línia per registre, `<input_id> <status> <vendor> <product>
<n urls> <job>` (`status` = `ok` \| `empty` \| `unavailable` \| `skipped`
si res és askable); surt amb codi 1 si zero registres es processen.

**L2** (`ARCHITECTURE.md` §4.4): **una crida de model per component que falta**,
en l'ordre `vendor → product → part` (mai `version`: només ve de l'input).
Cada crida viu dins d'un **job** (`data/jobs/<id>.json`, §6.10) disparat per
una persona (`--identity` obligatori) amb els passos `reading aliases` →
`fetching i/n` → `asking <provider>/<model>` → `validating` → `saving record`.
El prompt és `modes/_shared.md` + `batch/enrich-prompt.md` + un bloc de dades
(input, components fixats com a restriccions, candidats marcats *may be
wrong*, fonts com a `<<<SOURCE url=… status=ok|unavailable>>> … <<<END>>>`).

| Flag (L2) | Descripció |
|---|---|
| `--l2` | Etapa L2 |
| `<input_id>` / `--all-pending` | Un registre, o tots els que són PENDING/UNRESOLVED amb components buits. Un UNRESOLVED es reobre (→ PENDING, `reopen_new_evidence`) abans de la passada |
| `--identity` | Qui dispara els jobs (`trigger.kind = human`) |
| `--urls U ...` | Pàgines a llegir com a context (`cpeops.fetch`: `html.parser`, cache `data/cache/fetch/<sha1(url)>.json`, `fetch.max_urls`). **Sense `--urls`, L2 pren les URLs de `record.enrichment.l1`** (la cache de cerca, domini del vendor primer, agregadors al final — sessió 4a §11.13.4); si L1 no ha corregut o la cache no es pot llegir, l'única font és el text de l'input (`input:<id>`), citable però **mai verificada** |
| `--provider-config` | `providers.yml` alternatiu (defecte `config/providers.yml`, o l'exemple si no existeix) |
| `--provider` / `--model` | Sobreescriuen `tasks.enrich-l2` (p. ex. `--provider mock`, `--provider lmstudio`) |
| `--capture F` | Escriu un fitxer de replay: respostes per `(input_id, component)` + registres de fetch + sha1 del prompt |
| `--replay F` | Proveïdor i fetcher de replay sobre una captura: zero xarxa, mateix resultat, `source = agent-L2:replay/<provider>/<model>`; avisa si el prompt difereix de la captura |
| `--no-resolve` | Salta la cua *resolve again* (§4.5): per defecte, després d'escriure components, L0 torna a córrer en mode `entities` sobre la tripleta enriquida (vegeu `cpeops resolve`) |

Què escriu: el valor al component (l'anterior va a `component.history[]`),
`evidence[].verified` calculat pel codi (snippet subcadena literal del text
cachejat d'aquella URL), `confidence = min(model, l2.confidence_cap 0,85) ×
(1,0 si verificat, 0,5 si no)` i ≤ 0,40 sense evidència verificada; una
entrada a `record.enrichment.l2[]` per component amb `source`, `prompt_sha1`,
`usage`, `attempts` i `job`. **Resolve again (§4.5, sessió 3)**: quan s'ha
escrit algun component i el registre té vendor i product, L0 torna a córrer
en mode `entities` (un job `l0`, zero tokens) *abans* de decidir l'estat: si
el diccionari accepta la parella, les fonts passen a `dict:*` amb les
confiances de L0, els valors del model queden a `component.history[]` i el
registre pot ser RESOLVED encara que l'evidència del model no estigués
verificada (el diccionari és l'evidència); si no l'accepta, la proposta es
conserva i s'aplica l'assentament de L2: UNVERIFIED (`evidence_unverified`)
si algun component escrit no està verificat; UNRESOLVED
(`l2_failed:<component>` després de 3 intents, o `no_candidate` si tot són
`null`) si no s'ha escrit res; PENDING si tot el que s'ha escrit està
verificat. La verificació literal aplica un **plegat tipogràfic** a les dues
bandes (cometes corbades → ASCII, família de guions → `-`, NBSP → espai,
espais col·lapsats; mai case-fold — decisió 2026-08-24, cas Notepad++).
Pressupost (`policy.budget`): un job que superaria `tokens_per_record`,
`l2_calls_per_record` o `transport_failures_per_record` es tanca `cancelled`
amb el motiu i **no crida res**; una crida que no arriba al model (endpoint
mort, 401, timeout) compta a `usage.transport_failures`, no a `calls`, i
per tant no crema les crides L2 del registre (decisió 2026-08-24).
`transport_failures_per_record` es compta **per job** des del 2026-09-09
(D-26/F-25, S-10b): és el llançament en curs, no l'històric del registre —
un job nou sempre comença a zero, així que una avaria d'infraestructura no
bloqueja el registre per sempre. `tokens_per_record` i `l2_calls_per_record`
segueixen sent per registre i acumulats, sense canvis.
Sortida: una línia per component (`id component estat valor confiança job`),
una línia `resolve-again` i una per l'estat final; codi 1 si cap registre
tenia res a fer.

### cpeops resolve

```bash
cpeops resolve <input_id> --identity <el-teu-nom>                     # L0 sobre un registre PENDING
cpeops resolve --all-pending --identity <el-teu-nom>                  # tots els PENDING
cpeops resolve --all-pending --identity <el-teu-nom> --reopen         # també UNRESOLVED/RESOLVED (refresc de diccionari)
cpeops resolve <input_id> --identity <el-teu-nom> --query-mode both   # com el pipeline vell (títol, després entitats)
```

L0 (`ARCHITECTURE.md` §4.2): resoldre contra els diccionaris **sense cap
model**. Tot el que decideix és el motor congelat de `cpegen`
(`LocalDictionary.lookup`: parell exacte → àlies → clean+Dice amb marge;
`matcher.decide` / `classify`; `pipeline.apply_match`); `cpeops.resolve`
construeix l'índex des de `config/providers.yml → index` (snapshot oficial +
rangs + fitxers custom JSONL, sempre embolcallats en `LayeredDictionary`,
`dictionary_source` = capa que respon), tria la consulta i mapa el resultat
al registre amb la taula de confiances de §4.2. Carregar el snapshot (1,77M
entrades) triga ~45 s; l'índex es construeix un cop per ordre.

| Flag | Descripció |
|---|---|
| `<input_id>` / `--all-pending` | Un registre PENDING, o tots els PENDING |
| `--identity` | Qui dispara el job `l0` (`trigger.kind = human`) |
| `--query-mode` | `auto` (defecte: `entities` si el registre té vendor/product, `title` si no), `title` (Dice sobre l'input cru), `entities` (parell → àlies → Dice sobre `vendor + product`, amb el títol com a evidència de part/família — el *resolve again* de §4.5), `both` (títol primer, entitats si el títol no resol: la crida exacta de `pipeline.process_title`, per a la paritat M1x) |
| `--reopen` | Reobre UNRESOLVED/RESOLVED (→ PENDING, `reopen_dictionary_refresh`) abans de la passada; sense el flag, L0 refusa un registre que no sigui PENDING |
| `--provider-config` | `providers.yml` d'on llegir `index.*` |

Què escriu (un job `l0` per passada, passos `loading index` → `matching` →
`saving record`, zero tokens): `vendor`/`product` amb `dict:pair` 0,98,
`dict:alias` 0,95 o `dict:dice` = score (banda `auto`), `min(score, 0,84)`
(`flagged`) o `min(score, 0,79)` (`review`: marge estret o família versionada
sense el token al títol — també en un hit de parell); `part` amb `dict:part`
0,95 (parell sota una sola part, o evidència del títol) / 0,84 (part
ambigua), `rule:firmware_suffix` 0,95, `rule:appliance→os` 0,90 o
`rule:default_part` `a` 0,70; `version` **només de l'input** (`regex:title`
0,90 per patró dotted/year/build/release, 0,75 per número sol; absent → `*`,
`rule:absent→any`, 1,0, nota); `cpe` lligat pels components i validat;
`match` (`rule` amb `M1B-range`, `dictionary_source`, `version_source` amb
`new` = parell conegut i versió fora del diccionari, `dice`, `margin`,
`decision`, `matched_cpe`, `similarity`, `lookup_source`, `review_reason`,
`query_mode`); i **sempre** els top-5 `candidates` (§11.11.1). Quan hi ha una
proposta (`agent-*`, `search-heuristic`, `human:*`) i L0 no accepta, la
proposta es conserva (l'anterior va a `history` només si L0 accepta). Estat,
via `Tracker`: RESOLVED si el guard passa (llindars, CPE vàlid,
`version_source` ∈ {dict, range} o `*`); UNRESOLVED `ambiguous` (banda
`flagged`/`review`, candidats llistats) o `no_candidate` (res trobat, cap
proposta); PENDING si hi ha valors però el guard falla (proposta conservada, o
parell conegut amb versió nova → cas A de generació, sessió 5). Sortida: `id
mode font/banda regla estat motiu cpe job [nota]`; codi 1 si cap registre s'ha
processat.

Límit mesurat del mode `title` (sessió 3): els dígits de la versió formen
part de la clau Dice, així que `GIMP 2.10.28` cau a la banda `weak` (0,74)
encara que `gimp:gimp` existeixi; el pipeline vell mai consultava el títol sol
(sempre tenia entitats del lector). Candidat a millora mesurable, no
implementat.

### cpeops batch

```bash
cpeops batch --input data/inventory/titles.csv --origin rawPC --stage l0 --identity <el-teu-nom>
cpeops batch --records <id1> <id2> --stage l2 --identity <el-teu-nom>            # L2 + resolve again, captura per defecte
cpeops batch --records <id1> --stage l1 --identity <el-teu-nom> --replay captura.json  # L1 des d'una captura
cpeops batch --records <id1> --stage l1 --identity <el-teu-nom>                       # L1 en viu (search.provider: brave|serpapi)
cpeops batch --input in.csv --origin rawPC --stage l0 --reopen              # després d'un refresc de diccionari
cpeops batch --input out/raw_10k/fast/results.csv --origin rawPC --stage l0 \
    --query-mode both --entities-source agent-L2:local/qwen3-1.7b           # paritat M1x amb el pipeline vell
```

Corredor reprenible sobre molts registres (`ARCHITECTURE.md` §4.8, §4.9).
Entrada: CSV amb capçalera `title`/`input` (+ columnes opcionals `vendor`,
`product`, `version`, `update`, `target_sw` = entitats extretes per un lector,
que **exigeixen** `--entities-source` i s'escriuen com a proposta: font
`agent-L2:<provider>/<model>` amb l'input com a evidència no verificada i
confiança 0,40 — mai poden resoldre soles — o `human:<identitat>` a 1,0), JSONL
d'objectes `{"input": …}` o CSV gold sense capçalera (només es llegeix el
títol: les anotacions gold **no entren mai** en cap registre). Crea els
registres PENDING que falten; mai sobreescriu un registre existent.

| Flag | Descripció |
|---|---|
| `--input F --origin O` / `--records ID…` | Selecció (es poden combinar); `--limit N` |
| `--stage l0\|l1\|l2` | **L'etapa és el punt d'entrada de la cadena; `policy.auto_enrich` diu fins on arriba** (sessió 4a, `ARCHITECTURE.md` §11.13.3). `l0` (defecte): una passada L0, i després — sobre els registres que deixa *askable* — L1 amb `auto_enrich: l1` i L1 + L2 + resolve again amb `l1+l2`. `l1`: una passada de cerca (`cpeops.enrich.l1`: pistes `search-heuristic` a 0,50 i URLs), més L2 + resolve again amb `l1+l2`; necessita un proveïdor de cerca (`search.provider`; els clients en viu són la sessió 4b, `--replay <captura>` funciona ja). `l2`: L2 sobre els components *askable* (URLs de `record.enrichment.l1` si L1 ha corregut, si no només l'input) + resolve again |
| `--reopen` | Reobre terminals/UNRESOLVED (`reopen_dictionary_refresh`) i reprocessa també els ja fets en aquest batch |
| `--identity` | Qui llança el batch (`trigger.kind = batch`, `trigger.identity`) |
| `--batch-id` | Continua un batch; per defecte un id determinista de la selecció (etapa + origen + fitxer / ids), de manera que **rellançar la mateixa ordre reprèn**: un registre amb un job `l0` `done` d'aquest batch es salta |
| `--query-mode` | Com a `resolve` |
| `--entities-source` | Font de les columnes d'entitats de `--input` (obligatori quan n'hi ha) |
| `--no-capture` | No escriure `data/captures/<batch_id>.json` (per defecte ON, §11.11.3; gitignored) |
| `--render-every N` | Renderitza `data/tracker.md` cada N registres (defecte 50; 0 = només al final) |
| `--provider-config`, `--provider`, `--model`, `--replay` | Com a `enrich` (només amb `--stage l2` / `auto_enrich: l1+l2`) |

Garanties: `sweep_stale` a l'inici; cada registre s'escriu atòmicament
després de cada etapa; un job per (registre, etapa) amb `trigger.kind =
batch` + `batch_id`; els terminals es salten sense `--reopen`;
`policy.budget.tokens_per_run` s'aplica al llarg del run sumant els jobs del
batch (abans d'una passada L2, si `gastat + estimació > tokens_per_run` el
run s'atura net: els registres restants queden intactes i l'informe ho diu);
**zero registres processats → codi 1 i res escrit**. Sortida: una línia per
registre (`id estat motiu regla cpe [l2]`) a stdout i l'informe (processats,
creats, saltats, tokens, estats, captura) a stderr.

### cpeops web

```bash
cpeops web --queue data/gold/queues/gold-rawTFM_queue.csv --identity <el-teu-nom> [--port 8766]
cpeops web --candidates --identity <el-teu-nom> [--port 8766]
cpeops web --queue data/gold/queues/gold-rawTFM_queue.csv --candidates --identity <el-teu-nom>
cpeops web --identity <el-teu-nom> [--port 8766]              # només Today view (F10.7), sense veredicte
```

Portal local; `--identity` és sempre obligatori. `--queue`/`--candidates`
**ja no són obligatoris** des de F10.7: sense cap dels dos el servidor
arrenca igualment i serveix el Today view (`/today`) tot sol —
`/api/queue`/`/api/candidates` responen `{"ok": false}` (404) com sempre.

**Pestanya Queue — veredicte sobre components** (F10.5, D-16): recorre les
files de la cua sense veredicte final, mostra el registre (`part`, `vendor`,
`product`, `version`), els top-5 candidats i l'evidència literal, i ofereix
tres accions amb els mateixos guards que `tracker --set-state`:
**confirmar** (no toca cap component; segell `assisted.accepted_as_is: true`),
**editar** (escriu `human:<identity>` a 1,00 amb el valor previ a
`component.history[]`, re-lliga `record.cpe` pel validador — I-1 — i la
versió només verbatim de l'input o `*` — I-3) i **not software**
(`NOT_APPLICABLE` amb raó). Cada veredicte és una self-transition auditada a
`history.jsonl` (`verdict_confirmed` / `verdict_edited`); l'estat no canvia
(un RESOLVED editat es reobre primer amb `reopen_verdict_edited`). Confirmar
es **refusa** sobre un registre ja editat (D-17): re-desar la mateixa edició
(«Save edit (re-affirm)») re-afirma el veredicte. Tota acció accepta a més
una **nota** (text lliure) i **refs** (URLs consultades, una per línia) que
van al segell (`assisted.note`/`assisted.refs`, D-19): context de
l'anotador, no evidència — el codi no en verifica res i la resolució no ho
llegeix. Els valors dels components s'escriuen **crus** (`proset/wireless_wifi`,
no `proset\/wireless_wifi`); el binder escapa. `--identity` és obligatori
a l'arrencada; cua il·legible o buida → codi 1. Mai `candidates[]` es toca.

**Pestanya Candidates — veredicte sobre la proposta de generació**
(F10.6 §10, tancada mateixa jornada que S-6b): llista els registres en
`CANDIDATE`, ordenats per la puntuació mínima de rubric (A–G) i després
`updated_at` — els casos més febles primer. Mostra `record.proposal`
(`case`, `cpe`, `vendor_variant_blocked`) i el rubric complet. Tres accions
noves, totes self-transitions auditades via `Tracker.transition` (I-12,
cap `states.yml` nou):

- **Validar** (`CANDIDATE → VALIDATED`): promou `record.proposal.cpe` a
  `record.cpe` i transiciona; refusa si el registre no té `proposal`.
- **Rebutjar** (`CANDIDATE → REJECTED`): exigeix una raó del vocabulari
  (`wrong_vendor`, `wrong_product`, `wrong_version`, `wrong_part`,
  `duplicate`, `not_software`, `other`).
- **Reopen** (`NOT_APPLICABLE → PENDING`): només des de `NOT_APPLICABLE`;
  **neteja `record.assisted`** abans de transicionar (F-13) — si no,
  `export --gold`/`bias_report` reportarien com a viu un veredicte retirat.

L'editor de components de la pestanya Queue també val aquí, ara amb els
**11 atributs** de `cpegen.review_web.CPE_ATTRS` (abans 4): `part`
(restringit a `a`/`o`/`h` — no `*`/`-`, que `resolve.bound_cpe()` ignoraria
en silenci), `vendor`, `product`, `version` (I-3), `update`, `edition`,
`language`, `sw_edition`, `target_sw`, `target_hw`, `other`. **Important**:
`bias_report`/`export --gold` (F10.5) segueixen comparant només els 4
originals (`EDITABLE_GOLD`, àlies de `BIAS_COMPONENTS`) — editar els 7 nous
o afegir una alternativa no mou cap número del biaix. Un **editor
d'alternatives** (D-20) permet desar fins a 5 «veredictes diferits» per
registre (`relation` ∈ `component_identity`/`host_platform`/
`vendor_variant`/`renamed`/`other`); mai llegit per la resolució, el gold ni
la mesura de biaix — apareix a `export --gold` com a columna informativa.

Fitxer d'UI: `src/cpeops/verdict_ui.html` (una sola pàgina, cap dependència
externa); la caixa «jump to record» accepta un `input_id` directe o fa
coincidència exacta contra els títols ja carregats a la pestanya oberta —
no reimplementa `input_id_for` (sha1+`clean()`) en JavaScript.

**Today view — `/today`** (F10.7, ARCHITECTURE.md §4.9): operativa, sense
veredicte de components ni de candidats. Sis seccions, poll de
`/api/today` cada 2,5 s:

- **Candidates**: la mateixa llista que la pestanya Candidates (Validar/
  Rebutjar en línia).
- **Resolved for free**: registres `RESOLVED`, amb el cost en tokens
  **calculat** des del ledger (`JobStore.for_record`) — no assumit: un
  `RESOLVED` amb tokens gastats abans (una proposta L2 que L0 va acabar
  acceptant) mostra el cost real, no el badge «0 tokens».
- **In pipeline**: registres `PENDING`/`UNRESOLVED`/`UNVERIFIED`, cadascun
  amb un selector `l0`/`l1`/`l2` i un botó **Enrich**, que crida
  `POST /api/jobs {"record_ids": [id], "stage": "l0"|"l1"|"l2"}`. La
  crida **no** executa res al procés del servidor directament: encua el
  llançament a través de `cpeops.launcher.Launcher` (F-26/D-25, S-10b),
  que és l'única porta que llança `python -m cpeops batch --records <id>
  --stage <stage> --identity <identity>` com a subprocés en segon pla
  (mateixos flags que a la resta d'aquest document). Amb menys de
  `policy.launch.max_concurrent` (`providers.yml`, per defecte 1)
  llançaments corrent, el nou arrenca de seguida (`state: "running"`);
  altrament queda `state: "queued"` amb `position` (0 = corrent). Un
  segon `POST` amb el mateix `record_ids`+`stage` que un llançament
  **queued** es refusa (422, doble clic); mai contra un `running`
  (resolve-again legítim). Refusa (422) també un `record_ids` buit, un
  `stage` fora de `l0`/`l1`/`l2`, o un `input_id` inexistent — sense
  encuar res. El subprocés `cpeops batch` en si no canvia: la cua és
  només del portal, no del CLI (playbook §3).
- **Workers**: jobs `running` (ledger) i els 30 més recents de qualsevol
  estat; `GET /api/jobs[?record=<input_id>]` és l'API que ho alimenta
  (i fa avançar la cua de llançaments a cada crida, sense fil nou).
- **Launches** (F-24 complet, S-10b §3): sota Workers, una fila per
  llançament amb `state` (`queued`/`running`/`done`/`failed`, en vermell
  amb el motiu quan falla — «exited with N» o «zero records processed»,
  amb les últimes línies del log, sense refrescar a mà), nombre de
  registres, jobs `done`/`failed`/`cancelled` (comptats pel `JobStore`
  sobre `batch_id` en finalitzar) i un enllaç «log» que desplega el tail.
  `GET /api/jobs/launches` retorna la llista (més recents primer, màxim
  50); `GET /api/jobs/launches/<launch_id>/log?tail=N` les últimes `N`
  línies del log (per defecte 40, mai el fitxer sencer). Cada llançament
  té també un fitxer d'estat `data/jobs/launch-<ts>-<stage>.json` (mateix
  prefix que el log, reescrit sencer a cada canvi — disciplina `.tmp` +
  `os.replace` de F-23) que sobreviu un reinici del servidor.
- **Usage**: `JobStore.usage()` a 24 h (global) i 7 d (per origen).
- **Config**: `GET /api/config` — providers/tasks (tipus, model, **si**
  la variable d'entorn de la clau existeix, mai el seu valor), search,
  índex (backend, si l'snapshot oficial existeix, diccionaris custom),
  font oficial NVD, i `thresholds.yml` (`calibrated`,
  `calibration_archive`, `targets.precision`).

Fitxer d'UI: `src/cpeops/today_ui.html` (una sola pàgina, cap dependència
externa).

### cpeops calibrate

```bash
cpeops calibrate --labels data/gold/queues/gold-rawTFM_queue.csv --origin rawTFM \
    --out data/benchmarks/2026-09-01-calibration-rawTFM-pc
```

Procediment de calibratge (ARCHITECTURE.md §10.2) sobre una **mostra
etiquetada** ja tancada (una gold queue: `--labels`). Per cada component
actiu (`part`/`vendor`/`product`/`version`), escombra `[0.60, 0.99]` pas
`0.01`: a cada llindar, precisió = encerts / (mostres amb confiança ≥
llindar), cobertura = (mostres amb confiança ≥ llindar) / total. Tria el
llindar més baix la precisió del qual arriba a `targets.precision`
(`thresholds.yml`, 0,95 per defecte); si cap hi arriba, manté el valor
actual (mai abaixa l'objectiu). La confiança «crua» de cada mostra es
llegeix del registre tal com és avui — mai es torna a córrer L0: al
carril **cec** (`verdict: annotated` a la cua) el valor actual del
component *és* la proposta crua (el títol només ha passat per `cpegen
review`); al carril **assistit** (`record.assisted`), un component
confirmat és la proposta crua (correcte per construcció: confirmar no el
toca) i un component editat recupera la proposta crua de
`component.history[-1]` (§11.11.2). Els dos carrils es reporten **per
separat i combinats** — el carril assistit té una circularitat inherent
(«confirmar = correcte») que el carril cec no té; llegir només el
combinat pot amagar-ho.

`--out <dir>` escriu `PROVENANCE.md` + `metrics.json` — **agregats
només** (I-13): cap títol, cap `input_id`, cap resultat per fila. La
mostra etiquetada i els resultats per fila es queden a la màquina; només
l'agregat entra al repositori. Aplicar el resultat a `config/
thresholds.yml` (`calibrated: true`, `calibration_archive`, i qualsevol
`resolve` que canviï) és un pas manual de la sessió, no automàtic.

### cpeops export

```bash
cpeops export --results out/records/results.csv [--origin rawPC] [--state RESOLVED PENDING]
```

La vista `results.csv` del pipeline vell (columnes de `pipeline.RowResult`)
**generada des dels registres**, perquè `cpegen reclassify`, `vulns.py` i
les comparacions M1x segueixin funcionant: `vendor/product/version` = el que
va dir el lector (primer valor de `history` si L0 el va substituir),
`canonical_*`/`part`/`cpe` = valors actuals del registre, `rule` amb
`M1B-range` escrit com `M1B`, `version_source` pot valer `new`, `confidence`
= mínima dels components actius, `stage` = `l0`/`l2`, `tokens_in/out` = suma
d'`enrichment.l2[]`, `error` = `state_reason` dels UNRESOLVED. Zero registres
seleccionats → codi 1 i res escrit.

```bash
cpeops export --format nvd-xml --results out/dictionary-rawTFM.xml \
    [--origin rawTFM] [--provider-config config/providers.yml]
```

Exporta els diccionaris custom (`dictionaries/custom/*.jsonl`, filtrats per `ingest.public_origins` — I-13, mai material HDATA) com a **NVD CPE Dictionary 2.0 XML** (`<cpe-list>` amb `cpe-item`/`meta:item-metadata`/`cpe-23:cpe23-item`). Idempotent per construcció: sense rellotge ni lectura d'entorn, files ordenades per `cpeName`, dues execucions donen fitxers byte a byte idèntics. `cpe23-item` no porta l'atribut `@name` d'URI perquè `cpegen.wfn` no té cap binder d'URI. Zero entrades → codi 1 i res escrit.

### cpeops export --gold

```bash
cpeops export --gold data/gold/queues/gold-rawTFM_gold.csv --queue data/gold/queues/gold-rawTFM_queue.csv [--bias out/bias-rawTFM.json]
```

Fusiona la cua del portal cec amb els registres **segellats** (`record.assisted`)
en un CSV de gold: una fila per fila de la cua, mateix ordre, columnes de la
cua + `cpe`, `assisted`, `pipeline_version`, `accepted_as_is`, `refs`. Files cegues
finals (`annotated` / `not_software`) copiades tal qual (`assisted=false`,
`draft` descartat); registres segellats → `assisted=true`, `annotator` i
`timestamp` del segell, `verdict=annotated` amb `cpe` del registre (ha de
passar `validate_formatted_string`, si no `ExportError`) o `not_software`
si l'estat és `NOT_APPLICABLE`; `notes` = la nota del segell (per a
`not_software`, `state_reason | nota`) i `refs` = les URLs del segell separades
per espai (D-19); files sense res → obertes. Funció pura de
(cua, registres): dues execucions donen fitxers byte a byte idèntics. La
sortida viu al costat de la cua i és **fora de git** (I-13; comprova-ho amb
`git check-ignore`). `--bias` escriu només agregats: acord cec per component
i `exact_triple`, `accept_as_is_rate` i `edit_rate` del carril assistit, i
`anchoring_gap = accept_as_is_rate − exact_triple` (D-15). Zero files → codi
1 i res escrit.

### cpeops jobs / cpeops usage

```bash
cpeops jobs [--running] [--since 24h|7d|30m|<ISO>] [--record <input_id>]
cpeops usage [--since 24h|7d] [--by provider|task|origin] [--origin rawPC]
```

Llistats prims sobre `data/jobs/` (el *ledger*): `jobs` mostra id, estat,
registre, origen, últim pas, crides, tokens i `updated_at`; `usage` suma
`usage` dels jobs (crides, in/out/reasoning, total) agrupat per proveïdor,
tasca (= etapa del job) o origen. Són les mateixes funcions que llegirà la
vista "Today" (sessió 6). Codi 1 quan no hi ha cap job al rang.

## Variables d'entorn

| Variable | Descripció |
|---|---|
| `ANTHROPIC_API_KEY` | Clau per al proveïdor `anthropic` |
| `NVD_API_KEY` | Clau NVD (throttling 0,7 s vs 6,5 s sense) |
| `OPENAI_BASE_URL` | Endpoint per al proveïdor `openai` (Ollama, LM Studio, vLLM) |
| `LMSTUDIO_BASE_URL` | Endpoint per al proveïdor `lmstudio` (default `http://localhost:1234`) |
| `CPEGEN_PROVIDER` | Proveïdor per defecte (si no `--provider`) |
| `CPEGEN_MODEL` | Model per defecte (si no `--model`) |
| `CPEGEN_REASONING` | `on`/`off` per defecte |
| `CPEGEN_TEMPERATURE` | Temperatura per defecte |
| `CPEGEN_OPENAI_EXTRA` | JSON extra per a la petició OpenAI-compatible |
| `CPEGEN_SYSTEM_SUFFIX` | Sufix afegit al system prompt (e.g. ` /no_think`) |
| `CPEGEN_REPLAY_FILE` | Path JSON per al proveïdor `replay` (`cpegen`); a `cpeops` és `providers.replay.path_env` |
| `LOCAL_API_KEY`, `ANTHROPIC_API_KEY`, … | `cpeops`: noms de variable declarats a `config/providers.yml` (`api_key_env`); el fitxer mai conté claus |
| `<root>/.env` | `cpeops` (decisió 2026-08-24, sessió 3): carrega `KEY=VALUE` del `.env` de l'arrel del repo a l'entorn **sense sobreescriure** variables ja definides; mai imprimeix valors (només els noms carregats, a stderr); `--no-dotenv` ho desactiva. `cpegen` no el llegeix. Alternativa PowerShell sense carregador (`docs/l2-smoke-kit.md`): `Get-Content .env \| ForEach-Object { if ($_ -match '^\s*([^#=]+)=(.*)$') { [Environment]::SetEnvironmentVariable($matches[1].Trim(), $matches[2].Trim().Trim('"'), 'Process') } }` |
| `NEO4J_URL` | Endpoint Neo4j (per a `dict --build --from-neo4j`) |
| `NEO4J_USER` | Usuari Neo4j |
| `NEO4J_PASSWORD` | Password Neo4j |
| `NEO4J_DATABASE` | Base de dades Neo4j |

## Cicle complet típic

```bash
# 1. Inventari local
cpegen inventory --output data/inventory/inventory.csv

# 2. Pipeline de registres (L0, zero tokens; F10.8 substitueix el run antic)
cpeops batch --input data/inventory/inventory.csv --origin rawPC \
    --stage l0 --identity <el-teu-nom>

# 3. Vista results.csv des dels registres
cpeops export --results out/inv/results.csv

# 4. Vulnerabilitats
cpegen vulns --input out/inv/results.csv --output out/inv/vulns.csv
```
