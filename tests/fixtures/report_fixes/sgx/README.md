# SGX round 2: official distribution facts

These are original, read-only SGX captures. `manifest.json` records each URL,
retrieval time, HTTP status and SHA256. Redirect response bodies and their
official FileOpen PDF targets are separate records. Session tokens and request
authorization headers are not retained. `*.items.json`, `*.details.json` and
`*_pdf.txt` are explicitly derived inspection aids; the transport replay uses
original response bytes and the runtime parser reads the original PDFs.

The complete directory window is 2025-12-01 through 2026-12-03:

| Symbol | Directory rows | Dividend-like notices | Verified facts |
| --- | ---: | ---: | --- |
| G3B | 61 | 2 | 2026-11-30: SGD 0.1314, ex 2027-01-04, pay 2027-01-15, record 2027-01-05 |
| C38U | 110 | 12 | Three components per period; April includes old and REPL versions |
| XND | 12 | 0 | Available source, zero matching events |
| XUS | 12 | 0 | Available source, zero matching events |

No distribution detail is fabricated for XND/XUS: their evidence is the complete
official directory response with zero matching notices.

## Narrow official attachment verification

This is **only official attachment verification for multiple component
candidates** whose detail fields do not establish additivity. It is not general
body scraping, OCR or an LLM pipeline. Single actions such as G3B never read PDFs.
Unknown relationship structures or text fail closed; the implementation does
not assume that every SGX distribution has this three-component structure.

The adapter uses the existing provider's AuthorityHTTP request path and DataHub
material/parsed caches. Each redirect must remain an allowed `links.sgx.com`
official URL. Different attachment URLs must first be fetched or found in cache
and hashed; equal content is parsed once, with all URL/SHA256 associations
retained. Different bytes are conservatively treated as conflicting evidence,
even if a human might find equivalent wording. A new publication version uses
a separate material version; it cannot silently reuse an older URL version.

The supported affirmative notice structures explicitly connect total, period,
per-unit cents and taxable/tax-exempt/capital composition. Where the notice also
states payment and record dates in that structure, they must match detail.
Amounts use exact Fraction arithmetic, with no rounding or tolerance. A source
failure, missing required field, unsupported notice or disagreement makes the
whole symbol's SGX coverage unavailable, with no partial distribution totals.
Other symbols continue. Failed evidence retains already-read URL/hash records.

| Notice | Total cents | Taxable + exempt + capital cents | Currency evidence |
| --- | ---: | --- | --- |
| 2026-02-06 | 4.61 | 4.07 + 0.36 + 0.18 | Directly linked official detail rates all explicitly SGD |
| 2026-04-30 REPL | 3.98 | 3.65 + 0.27 + 0.06 | PDF explicitly says Singapore cents |
| 2026-08-12 | 2.04 | 1.80 + 0.19 + 0.05 | Directly linked official detail rates all explicitly SGD |

February/August PDFs say only `cents`; they do **not** themselves identify SGD.
The currency basis is recorded as
`unanimous_directly_linked_official_detail_rates`, rather than inferred from
Singapore geography or tax language. Unsupported or conflicting currency units
are rejected. This initial deterministic notice vocabulary is SGD-only;
single-component official detail rates are not restricted by this vocabulary.

The three PDF URL captures within each period are byte-identical. Round 7 keeps
one physical file per SHA256 while retaining all nine URL records, original
filenames and duplicate hashes in the manifest. SHA256 values are:

- February: `674f9f39daf3d1898487bcf51dc45847e614dd6dc3048fccd476e8c0ee6ff376`
- April REPL: `62739d81eb5ada9a63c2aa9de1ce2bf5c7aa75231d6ae87df6b86eb15774ecd0`
- August: `0b8682e9a9df83f29d12e29339d87f8e546fcf7c1376841b65b24ea8e589e20e`

Event `merge_evidence` and coverage `attachment_evidence` retain attachment
URLs, redirect URLs, SHA256, component refs and parsed proof (total, components,
exact fractions, units, period and currency basis). `pending_events()` preserves
that evidence. These are data fields for later presentation work, not new
display or trigger behavior.

## Replay and test boundaries

The actual provider replay exercises directory pagination, detail parsing,
version selection, material download/cache and PDF text parsing with offline
original HTTP bytes. Network requests are blocked by the test fixture. The
adversarial cases mutate those captured fields/text explicitly; they are not
passed off as source facts. No fixture amount or ticker selects production logic.

Historical C38U replay on 2026-08-19 yields one pending SGD 0.0204 distribution
(ex 2026-08-19, pay 2026-09-25); it exits on payment day and is absent from the
2026-12-03 pending view. April REPL uses the latest official publication times
and Actual Rate fields for SGD 0.0398. G3B on 2026-12-03 is pre-ex SGD 0.1314.

Run the requested focused tests plus `tests/validation/` with a fresh unique
`.codex-jobs/tmp/report-fixes-r2-<uuid>` basetemp each time. The existing
`pypdfium2` backend is reused; no package installation was needed. This replay
does not send reports or execute `main.py --once`.
