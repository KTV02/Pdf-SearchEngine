"""Format and ranking regressions using real indexes and the public search route."""
import time
from pathlib import Path

import pytest
from whoosh import index

from indexing import (
    _UNLIMITED_ANALYZER, PAGE_ENDS_FIELD, build_index_document, create_index_schema, has_search_v2,
    index_document_for_schema, open_index, pdf_missing_readable_page_tree,
)
from test_backend_units import create_test_index, search_ids, write_text_pdf


def document(doc_id, title, *pages):
    ends = []
    end = 0
    for page in pages:
        end += len(page)
        ends.append(str(end))
        end += 1
    return {
        "id": doc_id,
        "title": title,
        "path": f"/synthetic/{title}",
        "content": "\n".join([*pages, title]),
        "years": "",
        PAGE_ENDS_FIELD: ",".join(ends),
    }


def write_documents(ix, documents):
    with ix.writer() as writer:
        for doc in documents:
            writer.add_document(**index_document_for_schema(ix, doc))


def test_filename_and_identifier_tokens_through_search(backend_module):
    ix = create_test_index(backend_module, 2)
    write_documents(ix, [
        document("wanted", "AB-1.0007_X.PDF", "Rechnung AB-1-23 am 03.02.2024"),
        document("other", "AB-2.0007_Y.pdf", "Rechnung AB-2-23 am 03.02.2023"),
        document("ordered", "K.007.A.pdf", "Das ist A B C und das Ende."),
        document("reverse", "K.007.B.pdf", "Das ist C B A."),
    ])
    for query, ids in (
        ("AB-1-23", ["wanted"]), ('"AB 2 23"', ["other"]),
        ("03.02.2024", ["wanted"]), ('title:"k 007 a"', ["ordered"]),
        ("title:K.007.A.pdf", ["ordered"]), ('title:"K.007.A.PDF"', ["ordered"]),
        ("title:X", ["wanted"]), ("title:pdf", []), ("content:0007", []),
        ('"a b c"', ["ordered"]), ('"und das"', ["ordered"]), ("title:07", []),
    ):
        assert search_ids(backend_module, query) == ids


def test_v2_joins_confident_splits_but_keeps_raw_text_and_page_boundaries(backend_module):
    ix = create_test_index(backend_module, 2)
    docs = [
        document("joined", "Archiv.PDF", "Die Versiche-\nrung für das Oﬃce: Mu\u0308ller zahlt Bei\u00adträge."),
        document("page-break", "Umbruch.pdf", "Die Versiche-", "rung danach"),
        document("retained", "Liste.pdf", "Fach-\nBereich und Zahlungs-\n\nfrist"),
    ]
    write_documents(ix, docs)
    assert search_ids(backend_module, '"die versicherung"') == ["joined"]
    assert search_ids(backend_module, "versiche") == ["page-break", "joined"]
    assert search_ids(backend_module, "office Mu\u0308ller Beitraege") == ["joined"]
    assert search_ids(backend_module, "fachbereich zahlungsfrist") == []
    with ix.searcher() as searcher:
        stored = searcher.document(id="joined")
        assert stored["content"] == docs[0]["content"]
        assert stored["title"] == "Archiv.PDF"
        assert "content_recall" not in stored and "title_recall" not in stored


def test_literal_spelling_compound_and_typo_tiers(backend_module):
    ix = create_test_index(backend_module, 2)
    long_body = " Archivtext" * 250
    write_documents(ix, [
        document("literal", "Buch.pdf", "Müller Versicherung Vertrag Straße Beiträge" + long_body),
        document("folded", "Buch.pdf", "Mueller Krankenversicherung Vertrag Strasse Beitraege"),
        document("compound", "Buch.pdf", "Haftpflichtversicherung Vertrag"),
        document("linking", "Buch.pdf", "Versicherungsbeitrag Vertrag"),
        document("typo", "Buch.pdf", "Müller Versichrung Vertrag"),
        document("near-miss", "Buch.pdf", "Vorversicherungshaus Versicherung42 Vertrag"),
        document("wrong-and", "Buch.pdf", "Krankenversicherung Lieferung"),
    ])
    assert search_ids(backend_module, "Müller Versicherung Vertrag") == ["literal", "folded", "typo"]
    assert search_ids(backend_module, "Mueller")[:2] == ["folded", "literal"]
    assert search_ids(backend_module, "strasse Beitraege") == ["folded", "literal"]
    hits = search_ids(backend_module, "content:versicherung Vertrag")
    assert hits[0] == "literal" and hits[-1] == "typo"
    assert set(hits[1:-1]) == {"folded", "compound", "linking"}
    assert search_ids(backend_module, "title:Versicherung") == []
    assert search_ids(backend_module, "offjce") == []


@pytest.mark.parametrize("query, expected", [
    ('"Mueller Vertrag"', []), ('"Mueller Vertrag"~3', []),
    ("Mueller OR sichtbar", ["literal"]), ("Vertrag NOT Mueller", ["folded"]),
    ("(Mueller Vertrag)^2", []), ("Mueller^2", []), ("Mueller AND Vertrag", []),
    ("Mü* Vertrag", ["folded"]), ("Müller ODER Vertrag", []),
])
def test_advanced_syntax_stays_literal(backend_module, query, expected):
    ix = create_test_index(backend_module, 2)
    write_documents(ix, [
        document("folded", "A.pdf", "Müller Vertrag"),
        document("literal", "B.pdf", "sichtbar"),
    ])
    assert search_ids(backend_module, query) == expected


def test_year_constraint_and_amount_tiers(backend_module):
    ix = create_test_index(backend_module, 2)
    write_documents(ix, [
        document("exact", "A.pdf", "Versicherung 2024-02-29 Betrag 123,45"),
        document("folded", "K.2024.pdf", "Haftpflichtversicherung Betrag 123.45"),
        document("near", "C.pdf", "Krankenversicherung Datum 29. Februar 2024 Betrag 123.46"),
        document("invalid", "D.pdf", "Versicherung 2024-02-30 30. Februar 2024 AB-2024-01-03"),
        document("other", "E.pdf", "Versicherung September 12, 2023 / 12/31/2023"),
        document("distractor", "F.pdf", "Betrag 123 Position 45"),
    ])
    assert search_ids(backend_module, "123,45") == ["exact", "folded", "near"]
    hits = search_ids(backend_module, "versicherung years:2024")
    assert hits[0] == "exact" and set(hits[1:]) == {"folded", "near"}
    assert search_ids(backend_module, "years:2023") == ["other"]
    assert search_ids(backend_module, "years:24") == []


def test_indexing_handles_unicode_case_equivalents_in_month_names(backend_module):
    ix = create_test_index(backend_module, 2)
    write_documents(ix, [
        document("dotless", "A.pdf", "29. aprıl 2024"),
        document("dotted", "B.pdf", "APRİL 29, 2024"),
        document("long-s", "C.pdf", "2. ſeptember 2024"),
        document("invalid", "D.pdf", "31. aprıl 2024"),
    ])
    assert set(search_ids(backend_module, "years:2024")) == {"dotless", "dotted", "long-s"}
    assert ix.doc_count() == 4


@pytest.mark.parametrize("version", [1, 2])
def test_exact_long_identifiers_in_nested_queries(backend_module, version):
    ix = create_test_index(backend_module, version)
    write_documents(ix, [
        document("wanted", "A.pdf", "Rechnung AB-1-0023456"),
        document("wrong-digit", "B.pdf", "Rechnung AB-2-0023456 sowie AB-1-0023456-4"),
        document("wrong-position", "C.pdf", "Rechnung AB-2-0023456. Geliefert AB-1-0023456"),
    ])
    assert search_ids(backend_module, '(content:"Rechnung AB-1-0023456" OR fremd)^2') == ["wanted"]
    assert set(search_ids(backend_module, "Rechnung AND (AB-1-0023456 OR fremd)")) == {"wanted", "wrong-position"}
    assert search_ids(backend_module, "Rechnung NOT AB-1-0023456") == ["wrong-digit"]


def test_result_limit_and_no_stored_reads_for_unreturned_candidates(backend_module, monkeypatch):
    ix = create_test_index(backend_module, 2)
    write_documents(ix, [
        document(f"literal-{i}", "A.pdf", "Mueller")
        for i in range(48)
    ] + [
        document(f"recall-{i}", "A.pdf", "Müller Mueller" if i == 0 else "Müller")
        for i in range(8)
    ] + [document("typo", "A.pdf", "Muellerin")])
    from whoosh.reading import SegmentReader

    original = SegmentReader.stored_fields
    read = []

    def count_reads(self, docnum):
        read.append(docnum)
        return original(self, docnum)

    monkeypatch.setattr(SegmentReader, "stored_fields", count_reads)
    hits = search_ids(backend_module, "Mueller")
    assert len(hits) == len(set(hits)) == 50
    assert all(doc_id.startswith("literal") or doc_id == "recall-0" for doc_id in hits[:49])
    assert hits[-1].startswith("recall-") and hits[-1] != "recall-0"
    assert len(read) <= 50


def test_typos_bound_dictionary_scan_and_keep_short_words_literal(monkeypatch):
    import search_query

    class Reader:
        def expand_prefix(self, field, prefix):
            for i in range(1000):
                seen.append(i)
                yield f"{prefix}{i}".encode()

    class Searcher:
        schema = create_index_schema()

        def reader(self):
            return Reader()

    seen = []
    assert search_query.typo_queries(Searcher(), "content", "kat", float("inf")) == []
    assert seen == []
    monkeypatch.setattr(search_query, "MAX_TYPO_WORDS_SCANNED_PER_FIELD", 7)
    assert search_query.typo_queries(Searcher(), "content", "kater", float("inf")) == []
    assert len(seen) == 7


def test_local_rebuild_upgrades_and_retains_cloud_originals(backend_module, tmp_path, monkeypatch):
    module = backend_module
    ix = create_test_index(module, 1)
    pdf_folder = Path(module.PDF_FOLDER) / "test_index"
    pdf = pdf_folder / "A.007.X.pdf"
    write_text_pdf(pdf, "Rechnung AB-1-23")
    module.add_to_index("test_index", str(pdf), pdf.name)
    doc_id = module.calculate_file_hash(str(pdf))
    assert search_ids(module, "title:X") == []
    cloud_root = tmp_path / "synthetic-cloud"
    cloud_root.mkdir()
    module.save_index_config("test_index", {"mode": "hybrid", "cloud": {"root_path": str(cloud_root)}})
    cloud_doc = dict(document("cloud-synthetic", "B.1987.pdf", "Krankenversicherung"),
                     path=str(cloud_root / "B.1987.pdf"), file_md5="synthetic-checksum")
    write_documents(ix, [cloud_doc])
    calls = []
    monkeypatch.setattr(module, "queue_cloud_sync_task", lambda *args, **kwargs: calls.append(args))
    module.perform_maintenance_task("test_index", "rebuild", "rewrite-test")
    task = module.task_status["rewrite-test"]
    assert task["status"] == "done", task
    new_ix = module.open_index(module.get_index_folder_path("test_index"))
    assert has_search_v2(new_ix.schema)
    assert search_ids(module, "title:X") == [doc_id]
    assert search_ids(module, "versicherung years:1987") == ["cloud-synthetic"]
    assert calls == [("test_index",)]
    with new_ix.searcher() as searcher:
        assert searcher.document(id="cloud-synthetic")["file_md5"] == "synthetic-checksum"
        assert searcher.document(id="cloud-synthetic")["content"] == cloud_doc["content"]
    previous = index.open_dir(task["result"]["previous_index_backup"])
    assert not has_search_v2(previous.schema) and previous.doc_count() == 2

    pdf = pdf_folder / "B.008.Y.pdf"
    write_text_pdf(pdf, "Rechnung AB-2-23")
    module.add_to_index("test_index", str(pdf), pdf.name)
    assert search_ids(module, "title:Y") == [module.calculate_file_hash(str(pdf))]


def test_incremental_v2_pdf_keeps_the_literal_preview_data(backend_module):
    from reportlab.pdfgen.canvas import Canvas
    from test_backend_units import BYPASS_HEADERS

    module = backend_module
    create_test_index(module, 2)
    path = Path(module.PDF_FOLDER) / "test_index" / "Z.0009.PDF"
    path.parent.mkdir(parents=True)
    pdf = Canvas(str(path))
    pdf.drawString(40, 740, "Erste Seite")
    pdf.showPage()
    pdf.drawString(40, 740, "Rechnung AB-1-23")
    pdf.save()

    module.add_to_index("test_index", str(path), path.name)
    doc_id = module.calculate_text_hash(str(path))
    assert search_ids(module, "title:0009") == [doc_id]
    client = module.app.test_client()
    response = client.get("/find-hit-page", query_string={
        "index_name": "test_index", "id": doc_id, "q": "AB-1-23",
    }, headers=BYPASS_HEADERS)
    assert response.status_code == 200 and response.json == {"page": 2}
    with module.open_index(module.get_index_folder_path("test_index")).searcher() as searcher:
        saved = searcher.document(id=doc_id)
        assert saved["title"] == path.name and saved["path"] == str(path)
        assert saved["content"] == module.build_index_document(str(path), path.name)["content"]


@pytest.mark.parametrize("version", [1, 2])
def test_typo_recall_in_a_dense_prefix(backend_module, version):
    ix = create_test_index(backend_module, version)
    earlier = " ".join(f"vebeleg{i:04d}" for i in range(3000))
    write_documents(ix, [
        document("dense", "A.pdf", earlier),
        document("target", "B.pdf", "Vertrag Versicherung"),
    ])
    for query in ("vertrak", "versicherunk"):
        assert search_ids(backend_module, query) == ["target"]


def test_recall_with_required_numbers_and_hyphenated_words(backend_module):
    ix = create_test_index(backend_module, 2)
    write_documents(ix, [
        document("wanted", "Steuer.22.pdf", "Müller Vertrag 4711 Krankenversicherung 2024"),
        document("other", "RE2024.pdf", "Müller 4712 Krankenversicherung 2023"),
        document("third", "Kontoauszug 03.21.pdf", "Beleg"),
    ])
    for query in ("Mueller 4711", "Versicherung 2024", "Mueller-Vertrag", "years:2022"):
        assert search_ids(backend_module, query) == ["wanted"]
    assert search_ids(backend_module, "years:2024") == ["other"]
    assert search_ids(backend_module, "years:2021") == ["third"]
    assert search_ids(backend_module, "Mueller 4713") == []


@pytest.mark.parametrize("extension", ["*.seg", "*.toc"])
def test_local_repair_backs_up_unreadable_files_and_queues_cloud_sync(
        backend_module, tmp_path, monkeypatch, extension):
    module = backend_module
    create_test_index(module, 1)
    pdf = Path(module.PDF_FOLDER) / "test_index" / "Upload.pdf"
    write_text_pdf(pdf, "Beleg Reparatur")
    module.add_to_index("test_index", str(pdf), pdf.name)
    root = tmp_path / "synthetic-cloud"
    root.mkdir()
    module.save_index_config("test_index", {"mode": "hybrid", "cloud": {"root_path": str(root)}})
    broken = next(Path(module.get_index_folder_path("test_index")).glob(extension))
    broken.write_bytes(b"damaged")
    queued = []
    monkeypatch.setattr(module, "queue_cloud_sync_task",
                        lambda name, reason: queued.append((name, reason)) or "cloud-task")
    module.perform_maintenance_task("test_index", "rebuild", "repair")
    task = module.task_status["repair"]
    assert task["status"] == "done", task
    result = task["result"]
    assert result["repaired_unreadable_index"]
    assert queued == [("test_index", "maintenance_rebuild")]
    assert result["cloud_sync_task_id"] == "cloud-task"
    assert (Path(result["previous_index_backup"]) / broken.name).read_bytes() == b"damaged"
    assert search_ids(module, "Reparatur") == [module.calculate_file_hash(str(pdf))]


def test_remote_recovery_leaves_local_rebuild_in_progress(backend_module):
    staging = Path(backend_module.REMOTE_WORKER_STAGING_FOLDER) / "local-rebuild-test"
    staging.mkdir(parents=True)
    backend_module.recover_remote_worker_jobs()
    assert staging.is_dir()


def test_v3_byte_identical_uploads_and_blank_pdfs(backend_module):
    from pypdf import PdfWriter

    module = backend_module
    ix = create_test_index(module, 3)
    folder = Path(module.PDF_FOLDER) / "test_index"
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("front", "back"):
        pdf = PdfWriter()
        pdf.add_blank_page(width=100, height=100)
        pdf.add_metadata({"/Title": name})
        with (folder / f"Scan-{name}.pdf").open("wb") as file:
            pdf.write(file)
    original = folder / "Scan-front.pdf"
    copy = folder / "Scan-copy.pdf"
    copy.write_bytes(original.read_bytes())
    with ix.writer() as writer:
        module.add_to_index("test_index", str(original), original.name, ix=ix, writer=writer)
        with pytest.raises(module.DuplicateDocumentError):
            module.add_to_index("test_index", str(copy), copy.name, ix=ix, writer=writer)
        other = folder / "Scan-back.pdf"
        module.add_to_index("test_index", str(other), other.name, ix=ix, writer=writer)
    assert set(search_ids(module, "title:scan")) == {
        module.calculate_file_hash(str(original)), module.calculate_file_hash(str(other)),
    }
    assert copy.is_file()


def test_v3_groups_before_the_limit_and_paginates_other_files(backend_module):
    from test_backend_units import BYPASS_HEADERS

    module = backend_module
    ix = create_test_index(module, 3)
    write_documents(ix, [
        document(f"group-{n}", f"Version {n:02d}.pdf", "Gemeinsamer Vertrag")
        for n in range(60)
    ] + [document("unique", "Andere Datei.pdf", "Vertrag mit anderem Text")])
    client = module.app.test_client()
    params = {"index_name": "test_index", "q": "Vertrag"}
    response = client.get("/search", query_string=params, headers=BYPASS_HEADERS)
    assert response.status_code == 200 and len(response.json) == 2
    group = next(hit for hit in response.json if hit.get("has_versions"))
    variants = []
    offset = 0
    while offset is not None:
        response = client.get("/search-versions", query_string={
            "index_name": "test_index", "id": group["id"], "offset": offset,
        }, headers=BYPASS_HEADERS)
        assert response.status_code == 200
        assert len(response.json["versions"]) <= 25
        variants += response.json["versions"]
        offset = response.json["next_offset"]
    assert len(variants) == 59
    assert {hit["id"] for hit in variants} == {f"group-{n}" for n in range(60)} - {group["id"]}

    # The matched filename stays at the top even when other versions exist.
    params["q"] = 'title:"version 57"'
    response = client.get("/search", query_string=params, headers=BYPASS_HEADERS)
    assert [hit["id"] for hit in response.json] == ["group-57"]
    assert response.json[0]["has_versions"]


def test_v3_groups_spelling_and_typo_matches_across_ranking_tiers(backend_module):
    ix = create_test_index(backend_module, 3)
    write_documents(ix, [
        document("literal", "Mueller.pdf", "Müller Vertrag"),
        document("same-body", "Zweite.pdf", "Müller Vertrag"),
        document("different-body", "Dritte.pdf", "Müller Versicherung"),
    ])
    hits = search_ids(backend_module, "Mueller")
    assert hits == ["literal", "different-body"]
    hits = search_ids(backend_module, "müllr")
    assert len(hits) == 2 and "different-body" in hits


def test_v3_groups_similar_documents(backend_module):
    from test_backend_units import BYPASS_HEADERS

    ix = create_test_index(backend_module, 3)
    write_documents(ix, [
        document("source", "Basis.pdf", "Haftpflicht Rechnung Alpha"),
        document("variant-a", "Version A.pdf", "Haftpflicht Rechnung Beta"),
        document("variant-b", "Version B.pdf", "Haftpflicht Rechnung Beta"),
    ])
    response = backend_module.app.test_client().get("/similar-documents", query_string={
        "index_name": "test_index", "id": "source",
    }, headers=BYPASS_HEADERS)
    assert response.status_code == 200
    hit, = response.json["results"]
    assert hit["id"] in {"variant-a", "variant-b"} and hit["has_versions"]


def raw_pdf(*objects):
    """A PDF of exactly these objects. The first one is the catalog."""
    data, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return data + b"xref\n0 %d\n0000000000 65535 f \n%strailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (
        len(objects) + 1, table, len(objects) + 1, len(data))


def one_page_pdf(content):
    return raw_pdf(
        b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")


def test_page_content_that_ends_in_a_comment_is_indexed(tmp_path):
    # PyPDF2 never returned from this page (CVE-2023-36464).
    path = tmp_path / "comment.pdf"
    path.write_bytes(one_page_pdf(b"BT /F1 12 Tf 20 20 Td (Beispieltext) Tj ET %"))
    assert "Beispieltext" in build_index_document(str(path), "comment")["content"]


def test_pdf_without_page_tree_is_indexed_by_its_name(tmp_path):
    path = tmp_path / "Beispieltext 2024.pdf"
    path.write_bytes(raw_pdf(b"<< /Type /Catalog >>"))
    assert pdf_missing_readable_page_tree(str(path))
    with pytest.raises(RuntimeError, match="no readable page tree"):
        build_index_document(str(path), path.name)
    document = build_index_document(str(path), path.name, allow_metadata_only=True)
    assert "Beispieltext" in document["content"] and document["years"] == "2024"
    path.write_bytes(b"no PDF")
    assert not pdf_missing_readable_page_tree(str(path))


def test_long_rows_of_numbers_do_not_block_indexing(tmp_path):
    schema = create_index_schema()
    for field in ("title", "content"):
        schema[field].analyzer = _UNLIMITED_ANALYZER
    index.create_in(str(tmp_path), schema)
    ix = open_index(str(tmp_path))
    row = ",".join(["111"] * 50_000)
    longest = "'".join(["123"] * 40) + ".56"  # The limit does not reach real numbers,
    identifier = "1234567890" * 20  # and digits without separators have none.
    started = time.monotonic()
    with ix.writer() as writer:
        writer.add_document(**index_document_for_schema(ix, {
            "id": "row", "title": "row", "path": "/row",
            "content": f"{row} {longest} {identifier} 1.234.567,89 01.02.2024", "years": ""}))
    assert time.monotonic() - started < 20  # Two minutes without the limit.
    ix = index.open_dir(str(tmp_path))
    assert ix.schema["content"].analyzer == create_index_schema()["content"].analyzer
    with ix.searcher() as searcher:
        words = {word.decode() for word in searcher.lexicon("content")}
    assert {"111", longest, identifier, "1.234.567,89", "01.02.2024"} <= words
