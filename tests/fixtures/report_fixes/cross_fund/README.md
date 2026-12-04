# Round 5 cross-fund evidence

- `synthetic_same_document.json`: explicitly constructed SSE-shaped directory records, with full raw input retained. The URL, names and document are synthetic; no network acquisition and no claim that these funds share a manager. Three selected fund records must become one document with three identities.
- `production_distinct_documents.json`: exact three records from the original 2026-12-02 email, retaining titles, complete URLs, dates, names and original archive SHA256. These are different documents and must remain three rows.
- `manifest.json`: SHA256 of both input fixtures. No fixtures from earlier rounds are changed.
