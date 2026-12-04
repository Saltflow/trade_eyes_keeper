# Historical announcement-window replay

These seven original SSE/CNINFO JSON responses were fetched read-only through
the existing AnnouncementFetcher/AuthorityHTTP adapters on **2026-12-04**, for
the historical interval **2025-10-08 through 2026-12-02**. They are not the
original December 2 production snapshot. The manifest records URL, public query
parameters, capture time and SHA256 for each raw response. No credentials or
request authorization headers are included.

`test_real_december_two_historical_directory_replay` runs the actual adapters,
classification, acquisition filtering and report selection offline against
these raw responses. CNINFO parent responses and split-window responses are all
needed to verify complete collection rather than treating a capped first page
as the entire history. No PDF, network request or message delivery is involved
in the replay.

Both 520550 and 159209 have 14 candidates under the original production
**ordinary_days=7 / dividend_days=420** policy. The inclusive two-calendar-month
cutoff is 2026-10-02. Only the November 11 and October 19 distribution notices
remain: returned=2, display_truncated_count=0, no truncation note.

The separate 200/420 regression preserves the caller's acquisition settings:
both securities have 17 candidates and 3 in-window notices, including a quarterly
report; returned=3 and N=0. The production 14-to-2 case must not be claimed for
ordinary_days=200.

For provenance, the copied capture manifest also lists derived inspection files
(`*-derived.json` and `candidates.json`). Those redundant files are intentionally
not copied into the test fixture: they remain in the acquisition workspace
`.codex-jobs/tmp/r3-real-90ee3311fbc843b397b302a562ae1f96/`. Tests derive all facts
from the seven retained original responses and verify their hashes.
