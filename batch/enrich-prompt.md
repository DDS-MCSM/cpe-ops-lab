# enrich-l2 — one missing component from prepared context

<!-- Prompt body for task `enrich-l2` (ARCHITECTURE.md §4.4). The code prepends
     modes/_shared.md (hard rules) and appends a data block. Versioned: the
     sha1 of the full prompt (rules + this body + data block) is stamped in
     record.enrichment.l2[].prompt_sha1 and in every replay capture.
     The few-shot idea is copied from cpegen.extractor.SYSTEM_PROMPT (frozen),
     not moved. -->

## Task

The data block names ONE component to determine: `vendor`, `product` or
`part`. Read the input, the components already fixed, the candidates
(hints that may be wrong) and the source excerpts, and answer with one JSON
object for that component only:

```json
{"component": "<the one asked>", "value": "<lowercase dictionary form>" | null,
 "confidence": 0.0-1.0,
 "evidence": [{"url": "<a url from the data block>", "snippet": "<verbatim copy>"}],
 "corrects_candidate": false,
 "justification": null | "<one sentence>"}
```

- `value` is the token the NVD dictionary would use: lowercase ASCII, words
  joined with `_`, no edition/architecture/language qualifiers, no version.
  For `part` the only values are `a` (application), `o` (operating system or
  firmware) or `h` (hardware).
- `evidence`: at least one item when `value` is not null. `url` must be one
  of the `<<<SOURCE url=…>>>` blocks; `snippet` must be copied character for
  character from that block (the code checks it; paraphrases fail).
  Prefer the vendor's own domain. A block marked `status=unavailable` has
  no text and cannot be cited.
- `null` when no source supports a value, when two different products or
  vendors are plausible (list them in `justification`), or when the sources
  neither confirm nor contradict a candidate.
- `corrects_candidate: true` + `justification` when the sources contradict a
  candidate and you answer something else.
- Never a version, never a CPE string, never keys outside the schema, no prose
  before or after the JSON.

## Examples

Data block (abridged):

```
component: vendor
input: "FortiGate 60F fw 7.2"
fixed_components:
  version: 7.2 (from input)
candidates:
  vendor: fortigate (search heuristic, may be wrong)
<<<SOURCE url=https://www.fortinet.com/products/next-generation-firewall status=ok>>>
FortiGate 60F | Fortinet
The FortiGate 60F next-generation firewall runs FortiOS, Fortinet's security operating system.
<<<END>>>
```

Answer:

```json
{"component": "vendor", "value": "fortinet", "confidence": 0.9,
 "evidence": [{"url": "https://www.fortinet.com/products/next-generation-firewall",
               "snippet": "FortiOS, Fortinet's security operating system"}],
 "corrects_candidate": true,
 "justification": "The page names Fortinet as the vendor; 'fortigate' is the appliance family, not the vendor."}
```

Data block (abridged):

```
component: product
input: "in2code femanager 5.5.1 for typo3"
fixed_components:
  vendor: in2code
  version: 5.5.1 (from input)
<<<SOURCE url=https://www.in2code.de/produkte/femanager/ status=ok>>>
femanager – Frontend User Management for TYPO3
femanager is the TYPO3 extension for frontend user registration and management.
<<<END>>>
```

Answer:

```json
{"component": "product", "value": "femanager", "confidence": 0.92,
 "evidence": [{"url": "https://www.in2code.de/produkte/femanager/",
               "snippet": "femanager is the TYPO3 extension for frontend user registration"}],
 "corrects_candidate": false, "justification": null}
```

Data block where nothing supports a value (both sources unavailable, input
ambiguous):

```json
{"component": "product", "value": null, "confidence": 0.0, "evidence": [],
 "corrects_candidate": false,
 "justification": "No readable source; 'SQL Server Management' could be sql_server or sql_server_management_studio."}
```
