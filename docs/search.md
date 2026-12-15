# Search and index formats

Search uses Whoosh and BM25F. Keyword search returns up to 50 ranked results. Literal matches come first, with extra weight on filename matches. Alternate spellings and selected German compound components come next, followed by bounded typo and amount variants.

## Identical files and files with the same text

Format 3 uses the SHA-256 hash of the stored PDF bytes to identify standalone copies. A rebuild indexes the first copy and keeps the originals on disk. A hybrid index configured to archive a standalone copy when it finds the same cloud PDF also checks the bytes. Cloud entries keep their path-based IDs so each can still be managed at its source.

Byte-distinct PDFs with the same extracted body text share one result. The highest-ranked match represents the group, so a query for one filename shows that file first. **Show files with the same text** opens the other files, with separate previews, downloads and document actions. Groups load one page of files at a time. Blank text does not create a group.

## How formats 2 and 3 index text

- It lowercases Unicode text and keeps single letters, single digits, leading zeros and ordinary words such as `the` and `und`. Underscores, hyphens and most punctuation separate tokens. Dotted dates and decimals stay together. For example, `title:"archive 0007 x"` finds `Archive.0007_X.PDF`. The searchable title omits the final PDF extension. You can include it when typing the filename.
- The search projection composes Unicode, expands presentation ligatures such as `ﬃ`, removes soft hyphens and handles common invisible spacing marks. It joins a line-break hyphen when the next lowercase fragment is a recognized continuation, as in `Versiche-` followed by `rung`. The original fragments remain available to plain word searches. New extractions record page boundaries so this rule only joins within a page. Older stored text can lack those boundaries.
- Sparse indexed fields cover German spellings such as `Müller` and `Mueller`, `Straße` and `Strasse`, and `Beiträge` and `Beitraege` in either direction. A literal spelling ranks first. The same fields contain components of specific compounds, so `Versicherung` can find `Krankenversicherung`, `Haftpflichtversicherung` and `Versicherungsbeitrag`. To add a compound, register the complete form and its components in `_COMPOUND_TERMS` in [indexing.py](../app/backend/indexing.py) and test the literal match, the compound match and a similar word that should be excluded.
- `years:2024` matches an extracted year, alone or with words such as `Versicherung years:2024`. Format 2 recognizes standalone years and retains recent filename conventions such as `RE2024` and `Steuer.22`. In body text it uses calendar-valid dates, including ISO and English and German month names. A document can match several years. The year constraint adds no recency bonus.
- Stored titles, text and cloud checksums come from the originals. Preview page selection continues to look for literal text in the PDF, so a spelling variant or compound result may have no directly matching preview page.

## Query examples and limits

| Query | Behavior |
| --- | --- |
| `content:Mueller Vertrag` | Both words are required. The spelling variant for the first word applies only to the body. |
| `"Rechnung AB-1-0023456"` | Positional phrase with the identifier checked against stored text. IDs with seven or more digits are exact-only. Format 2 also preserves the single digits that distinguish `AB-1-23` from `AB-2-23`. |
| `123,45` | Literal amount first, then an equivalent decimal notation such as `123.45`, then one-digit changes in the units or cents, such as `123.46`. An isolated amount can be quoted or scoped. |
| `versichrung vertrag` | Typo candidates still require a match for each word. Words of 4–7 letters allow one edit and longer words allow two. Words of up to three letters stay literal. |
| `title:"annual report" OR content:invoice*` | Uses Whoosh phrase, Boolean and explicit wildcard syntax on the literal fields. |

Short numbers stay literal, so `4711` does not retrieve `4712`. Format 2 treats amounts as single tokens. Use the complete amount, because `1.234` or `56` alone no longer matches `1.234,56`.

Spelling, compound and typo expansion applies to up to six implicit AND clauses, including alphabetic hyphenations, required short numbers, optional `title:` and `content:` scopes and exact year constraints. Boolean expressions, quoted word phrases, proximity, negative clauses, boosts and wildcards use the literal parser. Typo search checks at most 4,096 dictionary entries per word and field and uses at most 12 candidates per word and field. Candidates share a short prefix with the query, so a typo at the start of a word or in a dense vocabulary can be missed. The typo pass has a half-second collection budget.

## Rebuild and rollback

Upgrading the image leaves existing indexes in their current format. The backend reads and writes each one with its own schema. Newly created indexes use format 3. Use **Rebuild** on the server to upgrade an existing index, or **Rebuild on worker** with a matching worker image. The rebuild adds any byte-distinct variants still present in the PDF folder and gives standalone documents byte-based IDs. **Optimize** keeps the existing format. See [Remote index workers](remote-workers.md).

Start with a backup and one index. For a local rebuild, allow space for two additional index copies for staging and backup if hard links are unavailable. Check document counts, representative searches, and latency and memory on your hardware before moving to the rest. A rebuild publishes one Whoosh generation and stores the previous folder under `.remote-workers/previous/<index>` in the index storage root. It reconstructs cloud entries from stored text and keeps their IDs and checksums. A normal cloud sync can apply subsequent changes independently.

If an index is unreadable, use **Rebuild** on the server. It backs up the damaged files and recreates the index from local PDFs. An upload-enabled index needs a nonempty source folder for this repair. Cloud documents reappear after the queued cloud sync succeeds. Check the task result for `repaired_unreadable_index` and `cloud_sync_task_id`. Keep a separate known-good backup because each rebuild replaces the previous automatic backup.

For a rollback, stop the application and workers and keep a copy of the current data. Restore a matching pre-rebuild index and metadata backup before using an older release. Older images can write incompatible document IDs or search fields into newer indexes. A restored index reflects its snapshot, so reconcile any uploads or cloud changes made after that snapshot.

## Reproduce the benchmark

From the repository root, build the test image, then run the benchmark with networking disabled. The format 1 and format 2 benchmark uses the same synthetic extracted texts and the current backend's writer projection and query policy. The script measures index creation and warm search including opening a searcher and reading result IDs. PDF extraction, HTTP and the metadata response are outside the timed interval. Each format runs in a separate process and removes its temporary index when done.

```sh
docker build --tag pdfsearch-tests --file app/tests/Dockerfile.test app
docker run --rm --network none \
  --mount "type=bind,src=$PWD/scripts/benchmark_search.py,dst=/benchmark_search.py,readonly" \
  pdfsearch-tests python /benchmark_search.py
```

The default run uses 750 documents and 30 warm repetitions per query. It includes 2,936 distinct words starting with `ve` that sort before `Versicherung`, to exercise typo lookup in a dense vocabulary. It reports labeled recall at 50, top results, build time, bytes on disk, peak RSS and per-query median and p95 in milliseconds.

### Sample run

Apple M3 host, Linux arm64 Docker container, 750 documents per format. These are host measurements. Raspberry Pi latency and memory still need measurement.

| Metric | Format 1 | Format 2 |
| --- | ---: | ---: |
| Labeled recall at 50 | 13/17 | 17/17 |
| Index size | 2,638,470 bytes | 2,528,369 bytes |
| Build time | 0.444s | 0.733s |
| Peak process RSS | 51.1 MiB | 54.5 MiB |

| Query type | Recall v1 → v2 | v1 median / p95 (ms) | v2 median / p95 (ms) |
| --- | ---: | ---: | ---: |
| Short ID | 1/1 → 1/1 | 0.59 / 0.64 | 0.61 / 0.62 |
| Long ID | 1/1 → 1/1 | 0.65 / 0.68 | 0.62 / 0.64 |
| Filename components | 0/1 → 1/1 | 0.30 / 0.32 | 0.52 / 0.54 |
| Date | 1/1 → 1/1 | 0.57 / 0.61 | 0.51 / 0.53 |
| Literal word | 1/1 → 1/1 | 0.54 / 0.58 | 0.56 / 0.57 |
| Amount | 3/3 → 3/3 | 2.76 / 3.19 | 1.23 / 1.28 |
| Spelling | 1/2 → 2/2 | 0.78 / 0.84 | 1.18 / 1.24 |
| Compound | 1/2 → 2/2 | 8.48 / 9.01 | 8.83 / 9.01 |
| OCR text | 0/1 → 1/1 | 0.56 / 0.59 | 0.73 / 0.76 |
| Typo | 1/1 → 1/1 | 0.97 / 1.00 | 0.96 / 0.99 |
| Dense prefix typo | 2/2 → 2/2 | 5.00 / 5.74 | 5.03 / 5.13 |
| Year constraint | 1/1 → 1/1 | 4.76 / 5.20 | 4.94 / 5.69 |
| Common word | — | 3.08 / 3.30 | 3.09 / 3.15 |
| No hits | — | 0.44 / 0.47 | 0.44 / 0.46 |

The short ID returned only its intended result in format 2. Format 1 also returned a distractor. In format 2, exact amounts and spellings ranked ahead of their variants, and the recovered filename and OCR matches both ranked first.
