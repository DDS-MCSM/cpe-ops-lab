# cpe-ops-lab

Eina per convertir **títols de programari en text lliure** (`Adobe Premiere Pro CC 2015 9.0.2`) en **noms CPE 2.3 validats** (`cpe:2.3:a:adobe:premiere_pro:9.0.2:*:*:*:*:*:*:*`), que és el que necessites per creuar un inventari de programari amb vulnerabilitats (CVE).

Principi de l'eina: **el model proposa, el codi valida**. Cap CPE es desa si no passa el validador de la gramàtica CPE 2.3, i un registre només queda `RESOLVED` si el vendor i el producte surten del diccionari oficial del NVD, mai només del que diu el model.

Aquesta és l'**edició docent** de cpe-ops (vegeu [NOTICE](NOTICE)): només els fitxers necessaris per **fer servir** l'eina. No inclou proves ni jocs d'avaluació.

> Tot el que s'executa aquí és local: el diccionari és un fitxer al teu disc i el model corre al teu ordinador amb LM Studio. L'única connexió a internet és la instal·lació de paquets amb `pip` i les descàrregues inicials.

## Requisits

- Windows 10 o 11 amb PowerShell.
- Python 3.10 o posterior (`python --version`). Comprovat amb Python 3.13.
- [LM Studio](https://lmstudio.ai) per al pas del model (secció 4).
- ~100 MB lliures per al diccionari del NVD.

## 1. Instal·la

Obre PowerShell a la carpeta del repositori:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
cpeops --version
```

Ha de respondre `cpeops 0.3.0`. Comprova que el validador funciona (no necessita ni diccionari ni model):

```powershell
cpeops validate "cpe:2.3:a:in2code:femanager:5.5.1:*:*:*:*:typo3:*:*"
```

Resposta esperada: `VALID    cpe:2.3:a:in2code:femanager:5.5.1:*:*:*:*:typo3:*:*`.

## 2. Descarrega el diccionari (no és al repositori)

Per resoldre títols l'eina necessita una instantània del diccionari CPE del NVD (agost de 2026). Pesa uns 89 MB i es distribueix com a **fitxers adjunts d'una release** del repositori, no dins de git:

| Fitxer | Mida (bytes) | SHA-256 |
|---|---|---|
| `cpe_dictionary.jsonl.gz` | 89 497 889 | `244A4124B499F47D1739E051191987C7F88F037A89953F16AD67BFFF111DD512` |
| `cpe_ranges.jsonl.gz` | 1 132 961 | `C9F72C550149A06AFA11C120B99D7973B3250C410408359056120AA0AD394B3E` |
| `cpe_terms.json.gz` | 1 109 708 | `F50017ECBE6A83F00775FC7DE7FB8BA7232756FA779402677860DB454954795D` |

Descarrega'ls des de la pàgina *Releases* del repositori i deixa'ls a `data\cache\` **de la carpeta de dades de l'exercici** (vegeu la secció 3). Per exemple, per a l'exercici `out\prova`:

```powershell
New-Item -ItemType Directory -Force out\prova\data\cache
# copia aquí els tres fitxers descarregats
Get-FileHash out\prova\data\cache\* -Algorithm SHA256
```

Els hashes han de coincidir amb la taula.

> **Si falta el diccionari** `batch` no dona cap error clar: acaba amb `batch: zero records processed (nothing eligible…)` i codi de sortida 1. La causa real és a `cpeops --data out\prova jobs`, on els treballs apareixen com `failed` amb l'últim pas `loading index`. Si veus això, revisa el pas 2.

## 3. Prepara l'entrada i la carpeta de dades

**Carpeta de dades per exercici.** Cada exercici té la seva pròpia carpeta de registres amb l'opció global `--data`:

```powershell
cpeops --data out\prova <subordre> ...
```

Tot el que genera l'eina (registres, historial, treballs) va a `out\prova\data\`. La carpeta `out\` no es versiona. Fes servir una carpeta diferent per a cada exercici i el diccionari del pas 2 dins de cadascuna.

**Format d'entrada.** `cpeops batch --input` llegeix un CSV amb una columna **`title`** (o `input`), un títol per fila; opcionalment, columnes d'entitats. Hi ha una mostra a `data\inventory\demo\titles_demo.csv` (175 títols reals d'un inventari SCCM públic; font a `PROVENANCE.md`).

> **L'`inventory.csv` de `win-audit-lab` no es pot passar tal qual.** Té altres columnes (`name`, `version`, `publisher`…) i va en UTF-8 amb BOM; si el passes directament, `batch` acaba amb `zero records processed`. Cal un pas previ que el converteixi a una columna `title`; aquesta eina no el porta.

## 4. Configura el model (LM Studio)

El pas L0 només mira el diccionari, sense model. Amb títols en text lliure reals, **L0 sol deixa gairebé tot en `UNRESOLVED`** (`no_candidate`), de manera que el pas del model (L2) és necessari.

1. Obre LM Studio, descarrega un model instruct petit (la configuració d'exemple fa servir *Qwen3-4B-Instruct-2507*) i **carrega'l**.
2. A la pestanya *Developer*, inicia el servidor local (`http://127.0.0.1:1234`).
3. Comprova que respon i mira l'**identificador exacte** del model:

```powershell
(Invoke-RestMethod http://127.0.0.1:1234/v1/models).data.id
```

4. Copia la configuració d'exemple (`config\providers.yml` no es versiona) i edita-la:

```powershell
Copy-Item config\providers.example.yml config\providers.yml
```

   - a `tasks: enrich-l2:`, canvia `model:` per l'identificador que ha mostrat LM Studio (per exemple `qwen/qwen3-4b-2507`; el valor d'exemple `qwen3-4b-instruct-2507` només serveix si el teu LM Studio el diu així);
   - a `search:`, posa `provider: none`: aquesta edició no fa servir cerca a internet (l'exemple porta `brave`, que demana una clau d'API; els exercicis s'han provat amb `none`).

Les entrades `generate-b`, `generate-c` i `audit` del fitxer d'exemple apunten a models que no necessites per a aquests exercicis.

## 5. Executa

**L0 sobre la demo** (sense model; limita'l a 40 per anar ràpid):

```powershell
cpeops --data out\prova batch --input data\inventory\demo\titles_demo.csv --origin demo --stage l0 --identity <el-teu-nom> --limit 40
```

`--identity` és el teu nom: queda a l'historial de cada canvi d'estat. El resultat de la demo amb L0 sol són registres `UNRESOLVED`; és l'esperat.

**L2 amb el model** sobre uns quants registres (mateix `--input`, selecciona els primers `--limit`):

```powershell
cpeops --data out\prova batch --input data\inventory\demo\titles_demo.csv --origin demo --stage l2 --identity <el-teu-nom> --limit 10
```

Cada registre fa una crida al model per cada component que falta (vendor, producte, part), així que tarda. El que el model proposa passa després pel diccionari: pot acabar `RESOLVED`, `UNVERIFIED` (el model proposa però no hi ha evidència al diccionari) o continuar `UNRESOLVED`. Si l'execució s'interromp, torna a executar la mateixa ordre: continua on era.

Mira què ha passat amb els treballs:

```powershell
cpeops --data out\prova jobs
```

## 6. Obre el portal

```powershell
cpeops --data out\prova web --identity <el-teu-nom>
```

Obre `http://127.0.0.1:8766/today`. La vista *Today* mostra els registres resolts, els que són al pipeline, l'ús de tokens i la configuració. Atura el servidor amb `Ctrl+C`.

## 7. Exporta

```powershell
cpeops --data out\prova export --results out\prova\results.csv
```

Genera un `results.csv` amb una fila per registre (`title`, `vendor`, `product`, `version`, `cpe`, `valid`, `rule`…).

## 8. Revisa a mà els títols no resolts

Després del pas 5 hi haurà títols que queden `UNRESOLVED` o `UNVERIFIED`. Els pots revisar a mà amb el segon portal de l'eina, `review`: mostra un títol cada vegada, et deixa marcar-hi el vendor, el producte i la versió, cerca al diccionari oficial mentre escrius i construeix el CPE amb el mateix validador.

**1. Exporta els títols no resolts** de la carpeta de dades de l'exercici:

```powershell
New-Item -ItemType Directory -Force out\review
cpeops --data out\prova export --results out\review\unresolved.csv --state UNRESOLVED UNVERIFIED
```

**2. Converteix-los en una cua de revisió** (`--n-random 100000` vol dir «tots»; el diccionari hi afegeix suggeriments):

```powershell
cpeops sample --input out\review\unresolved.csv --output out\review\queue.csv --origin demo --n-random 100000 --n-hard 0 --dict out\prova\data\cache\cpe_dictionary.jsonl.gz
```

**3. Obre el portal de revisió** sobre aquesta cua:

```powershell
cpeops review --queue out\review\queue.csv --identity <el-teu-nom> --port 9000 --terms out\prova\data\cache\cpe_terms.json.gz --dict out\prova\data\cache\cpe_dictionary.jsonl.gz
```

Obre `http://127.0.0.1:9000/`. Atura el servidor amb `Ctrl+C`. Les opcions `--terms` i `--dict` són necessàries perquè `review` busca el diccionari a l'arrel del repositori i no a la carpeta de dades de l'exercici.

> **El que decideixes a `review` es desa a la cua** (`out\review\queue.csv`: veredicte, títol anotat i CPE), **no als registres de `cpeops`**. El portal del pas 6 i el `results.csv` del pas 7 no canvien. Els dos portals són independents: `review` serveix per estudiar i anotar els casos difícils, no per tancar-los dins del pipeline.

## Què hi ha al repositori

| Ruta | Contingut |
|---|---|
| `src/cpeops/`, `src/cpegen/` | El codi (`cpeops` és l'ordre; `cpegen` és un àlies de la mateixa ordre) |
| `config/providers.example.yml` | Configuració d'exemple dels models |
| `config/thresholds.yml`, `config/aggregators.txt` | Llindars i dominis agregadors |
| `data/inventory/demo/` | 175 títols de demostració i la seva procedència |
| `dictionaries/custom/`, `data/dictionaries/motherhacker.csv` | Diccionari comunitari petit, inclòs |
| `lib/schemas/`, `templates/states.yml`, `modes/`, `batch/` | Esquemes, estats i prompts del model |
| `docs/` | Referència de l'ordre (`cli-reference.md`), regles de coincidència i CPE 2.3 |

Les referències dels documents de `docs/` a fitxers com `ARCHITECTURE.md` o `tests/` apunten al repositori d'origen i no són aquí.

## Problemes habituals

| Símptoma | Causa probable |
|---|---|
| `batch: zero records processed` i codi 1 | Falta el diccionari a la carpeta de dades (pas 2), o l'entrada no té columna `title`. Mira `cpeops --data … jobs`: `failed · loading index` vol dir diccionari |
| Els registres de L0 són tots `UNRESOLVED` | Normal amb títols en text lliure: cal el pas L2 amb el model |
| `cpeops: config/providers.yml not found; using providers.example.yml` | No has copiat la configuració (pas 4); funciona, però amb el model d'exemple |
| L2 falla o és molt lent | LM Studio no té el servidor engegat, o el model del fitxer (`model:`) no és el que has carregat. Torna a mirar `…/v1/models` |
| `Activate.ps1` no s'executa | Política d'scripts de PowerShell. Fes servir directament `.\.venv\Scripts\cpeops.exe` en comptes d'activar l'entorn |
| El portal no respon | Un altre programa ja fa servir el port 8766: afegeix `--port 8767` |

## Llicència

Apache-2.0 (fitxer `LICENSE`), amb atribució al projecte d'origen a [NOTICE](NOTICE).
