#!/usr/bin/env python3
"""Offline search benchmark with identical extracted text in both formats."""
import argparse
import math
import platform
import random
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from itertools import product
from string import ascii_lowercase
from pathlib import Path

from whoosh import index

from indexing import PAGE_ENDS_FIELD, create_index_schema, index_document_for_schema, restrict_index_unpickling
from indexing import searchable_title_text
from search_query import search_documents


CASES = (
    ("short-id", "AB-1-23", ("short-id",)),
    ("long-id", 'content:"Beleg AB-1-0023456"', ("long-id",)),
    ("filename", 'title:"archiv 0007 x"', ("filename",)),
    ("date", "03.02.2024", ("date",)),
    ("literal", "bildschirmhalterung", ("typo",)),
    ("amount", "827,63", ("amount", "amount-alt", "amount-near")),
    ("spelling", "Müller Vollmacht", ("literal", "spelling")),
    ("compound", "Versicherung Vertrag", ("literal", "compound")),
    ("ocr", "Einwohnermeldung office", ("ocr",)),
    ("typo", "bildschrimhalterung montage", ("typo",)),
    ("dense-typo", "versicherunk", ("literal", "year")),
    ("year", "Versicherung years:2024", ("year",)),
    ("common", "Rechnung", ()),
    ("miss", "unauffindbarerbegriff", ()),
)


def document(doc_id, title, body, years=""):
    return {
        "id": doc_id,
        "title": title,
        "path": f"/synthetic/{title}",
        "content": "\n".join((body, title, searchable_title_text(title))),
        "years": years,
        PAGE_ENDS_FIELD: str(len(body)),
    }


def corpus(count):
    examples = [
        document("short-id", "A.01.pdf", "Beleg AB-1-23"),
        document("short-decoy", "A.02.pdf", "Beleg AB-2-23"),
        document("long-id", "B.01.pdf", "Beleg AB-1-0023456"),
        document("long-decoy", "B.02.pdf", "Beleg AB-2-0023456 / AB-1-0023456-4"),
        document("filename", "Archiv.0007_X.PDF", "Anhang zum Angebot"),
        document("date", "Kalender.pdf", "Termin am 03.02.2024", "2024"),
        document("amount", "Betragsbeispiel-A.pdf", "Kontobeispiel 827,63 EUR " + "zusätzliche Information " * 120),
        document("amount-alt", "Betragsbeispiel-B.pdf", "Kontobeispiel 827.63 EUR"),
        document("amount-near", "Quittung.pdf", "Zahlung 827.64 EUR"),
        document("amount-decoy", "Abrechnung.pdf", "Betrag 827, Position 63 EUR"),
        document("literal", "Vollmacht.pdf", "Müller Vollmacht Versicherung Vertrag " + "Anlage zum Antrag " * 260),
        document("spelling", "Autorisierung.pdf", "Mueller Vollmacht"),
        document("compound", "Police.pdf", "Krankenversicherung Vertrag"),
        document("ocr", "Meldung.pdf", "Einwohnermel-\ndung für das Oﬃce"),
        document("typo", "Ergonomie.pdf", "Bildschirmhalterung Montage inkl. Befestigung"),
        document("year", "Police.2024.pdf", "Versicherung ab 2024-01-08", "2024"),
    ]
    vocabulary = (
        "Rechnung Vertrag Rechnung Material Artikel Betrag Auftrag Beitrag Zugang Geschäftsnummer "
        "die und zum in auf der für nach Seite Anbieter Abrechnung Übersicht "
        "invoice amount price and charges shipment account customer reference monthly payment "
        "März Geschäft Rückfrage Rückseite Rücksendung Betriebsnummer Eingangsbestätigung Prüfen"
    ).split()
    rng = random.Random(21)
    suffixes = product(ascii_lowercase, repeat=3)
    for position in range(count - len(examples)):
        words = rng.choices(vocabulary, k=rng.choice((25, 100, 300, 450)))
        body = (
            f"Rechnung Nr X-{position}-42. Lieferung am {position % 28 + 1:02d}.05.2023. "
            f"Position {position:04d} Rabatt {position % 40},00 EUR. "
            # Thousands of words sort before Versicherung in the same prefix.
            + " ".join("vebeleg" + "".join(next(suffixes)) for _ in range(4))
            + " " + " ".join(words)
        )
        examples.append(document(f"decoy-{position:04d}", f"Anlage_{position:04d}-R.pdf", body, "2023"))
    return examples


def run(version, count, repeats):
    restrict_index_unpickling()
    documents = corpus(count)
    with tempfile.TemporaryDirectory(prefix="search-benchmark-") as directory:
        started = time.perf_counter()
        ix = index.create_in(directory, create_index_schema(version))
        writer = ix.writer()
        for document_fields in documents:
            writer.add_document(**index_document_for_schema(ix, document_fields))
        writer.commit(optimize=True)
        build_seconds = time.perf_counter() - started
        disk_bytes = sum(path.stat().st_size for path in Path(directory).iterdir() if path.is_file())

        def search(query):
            elapsed = time.perf_counter()
            with ix.searcher() as searcher:
                ids = [hit["id"] for hit in search_documents(searcher, query)]
            return ids, (time.perf_counter() - elapsed) * 1000

        outcomes = {label: search(query)[0] for label, query, _ in CASES}
        times = {label: [] for label, _, _ in CASES}
        for _ in range(repeats):
            for label, query, _ in CASES:
                _, milliseconds = search(query)
                times[label].append(milliseconds)

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform != "darwin":
            rss *= 1024
        print(f"v{version}, {count} documents on {platform.system()} {platform.machine()}")
        print(f"Build {build_seconds:.3f}s | {disk_bytes:,} bytes | peak RSS {rss / 1024 ** 2:.1f} MiB")
        print(f"{'case':<10} {'recall@50':>10} {'median ms':>10} {'p95 ms':>10}  top 3")
        for label, _, expected in CASES:
            ids = outcomes[label]
            hit_count = len(set(ids) & set(expected))
            recall = f"{hit_count}/{len(expected)}" if expected else "—"
            samples = sorted(times[label])
            p95 = samples[math.ceil(0.95 * len(samples)) - 1]
            print(f"{label:<10} {recall:>10} {statistics.median(samples):10.3f} {p95:10.3f}  "
                  + (", ".join(ids[:3]) or "—"))
        print(flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=("1", "2", "both"), default="both")
    parser.add_argument("--documents", type=int, default=750)
    parser.add_argument("--repeats", type=int, default=30)
    args = parser.parse_args()
    if not 500 <= args.documents <= 1000 or args.repeats < 1:
        parser.error("Use 500–1000 documents and at least one repeat.")
    if args.version == "both":
        # Separate processes keep the peak RSS for each format independent.
        for version in ("1", "2"):
            subprocess.run(
                [sys.executable, __file__, "--version", version, "--documents", str(args.documents),
                 "--repeats", str(args.repeats)], check=True,
            )
    else:
        run(int(args.version), args.documents, args.repeats)


if __name__ == "__main__":
    main()
