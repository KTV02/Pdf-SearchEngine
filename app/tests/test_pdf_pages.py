"""Every page of a PDF keeps its own content, and the numbers on it can be found."""
import convert_folder
import pypdf
import pytest
from indexing import build_index_document, extract_page_text, index_document_for_schema
from pypdf import PdfReader
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from reportlab.pdfgen import canvas
from test_backend_units import create_test_index, search_ids, write_text_pdf
from test_search_v2 import one_page_pdf

# PyPDF2 told readers apart by their address in memory. After the address was used
# again, the result had a copy of an earlier page instead of the real one.
MANY = 120


def page_texts(path):
    return [page.extract_text().strip() for page in PdfReader(str(path)).pages]


def test_compressing_and_merging_keep_every_page(backend_module, tmp_path):
    pdf = canvas.Canvas(str(tmp_path / "long.pdf"))
    for number in range(MANY):
        pdf.drawString(72, 720, f"Seite {number}")
        pdf.showPage()
    pdf.save()
    backend_module.compress_pdf(str(tmp_path / "long.pdf"), str(tmp_path / "compressed.pdf"))
    assert page_texts(tmp_path / "compressed.pdf") == [f"Seite {number}" for number in range(MANY)]

    parts = [tmp_path / f"{number}.pdf" for number in range(MANY)]
    for number, part in enumerate(parts):
        write_text_pdf(part, f"Teil {number}")
    backend_module.merge_pdf_files([str(part) for part in parts], str(tmp_path / "merged.pdf"))
    assert page_texts(tmp_path / "merged.pdf") == [f"Teil {number}" for number in range(MANY)]


def test_ocr_keeps_every_page_and_writes_the_result_once(monkeypatch, tmp_path):
    pdf = canvas.Canvas(str(tmp_path / "input.pdf"))
    for number in range(MANY):
        pdf.drawString(72, 720, f"Scan {number}")
        pdf.showPage()
    pdf.save()

    def recognize(number, **options):
        if number == 7:
            raise RuntimeError("Tesseract failed")
        write_text_pdf(tmp_path / "page.pdf", f"Erkannt {number}")
        return (tmp_path / "page.pdf").read_bytes()

    writes = []
    write = convert_folder.PdfWriter.write
    monkeypatch.setattr(convert_folder.PdfWriter, "write", lambda self, file: writes.append(write(self, file)))
    monkeypatch.setattr(convert_folder, "get_pdf_page_count", lambda path: MANY)
    monkeypatch.setattr(convert_folder, "wait_for_resources", lambda should_pause: None)
    monkeypatch.setattr(convert_folder, "convert_from_path", lambda path, first_page, **options: [first_page - 1])
    monkeypatch.setattr(convert_folder, "correct_image_orientation", lambda image: image)
    monkeypatch.setattr(convert_folder, "image_to_pdf_or_hocr", recognize)
    convert_folder.convert_pdf_to_searchable(str(tmp_path / "input.pdf"), str(tmp_path / "output.pdf"))

    assert page_texts(tmp_path / "output.pdf") == [
        f"Scan {number}" if number == 7 else f"Erkannt {number}" for number in range(MANY)]
    assert len(writes) == 1


def shown(*parts, gap=0):
    """Text pieces with a gap between them, in thousandths of the font size, and no space character."""
    # Two ones stand closer together in many fonts.
    gaps = [gap - 74 if before[-1] == after[0] == "1" else gap for before, after in zip(parts, [*parts[1:], " "])]
    return "[%s] TJ" % " ".join(f"({part}) {-space}" for part, space in zip(parts, gaps))


def boxes(value, pitch):
    return f" {pitch} 0 Td ".join(f"({char}) Tj" for char in value)


def page_of(*lines):
    content = " 0 -20 Td ".join(f"{line} 1 0 0 1 20 {700 - 20 * number} Tm" for number, line in enumerate(lines, 1))
    return one_page_pdf(f"BT /F1 10 Tf 20 700 Td {content} ET".encode())


@pytest.mark.parametrize("line, text", [
    (shown(*"RE-2024-1100110022", gap=125), "RE-2024-1100110022"),
    (shown(*"4711081511", gap=300), "4711081511"),
    (boxes("DE89370400440532013000", 14.4), "DE89370400440532013000"),
    (shown("740", "118", "265", "339", gap=200), "740118265339"),
    (shown("01.", "02.", "2024", gap=167), "01.02.2024"),
    # Columns, words and separate numbers stay apart.
    (boxes("1234567", 20), "1 2 3 4 5 6 7"),
    (shown("so", "ist", "es", "an", "12", "2024", gap=333), "so ist es an 12 2024"),
    (shown("a", "b", "c", "und", "5", "kg", gap=333), "a b c und 5 kg"),
    ("(4 7 1 1 0 8) Tj", "4 7 1 1 0 8"),
])
def test_text_with_gaps_keeps_values_together(tmp_path, line, text):
    path = tmp_path / "gaps.pdf"
    path.write_bytes(page_of(line))
    assert extract_page_text(PdfReader(str(path)).pages[0]).split("\n")[0].strip() == text


@pytest.mark.parametrize("version", [1, 2, 3])
def test_long_numbers_are_found_in_every_index_format(backend_module, tmp_path, version):
    numbers = {
        "plain": ("(20240012345678901234567890) Tj", "20240012345678901234567890"),
        "separators": ("(RE-2024/0012-3456789) Tj", "RE-2024/0012-3456789"),
        "spaced": (shown(*"INV2024110011", gap=125), "INV2024110011"),
        "boxes": (boxes("DE89370400440532013000", 14.4), "DE89370400440532013000"),
        "groups": (shown("740", "118", "265", "339", gap=200), "740118265339"),
        "amount": ("(1.234.567.890,12) Tj", "1.234.567.890,12"),
    }
    ix = create_test_index(backend_module, version)
    with ix.writer() as writer:
        for name, (line, _) in numbers.items():
            path = tmp_path / f"{name}.pdf"
            path.write_bytes(page_of("(Rechnung Nr.) Tj", line))
            document = build_index_document(str(path), path.name, document_id=name)
            writer.add_document(**index_document_for_schema(ix, document))
    for name, (_, number) in numbers.items():
        assert search_ids(backend_module, number) == [name]
        assert search_ids(backend_module, f'"{number}"') == [name]


def recognized_page(text, table):
    """A page with a font like the one of Tesseract: two bytes for each character, and a table for them."""
    page = pypdf.PdfWriter().add_blank_page(595, 842)
    content, characters = DecodedStreamObject(), DecodedStreamObject()
    content.set_data(b"BT 3 Tr /f-0-0 12 Tf 72 700 Td <%s> Tj ET" % text.encode("utf-16-be").hex().encode())
    characters.set_data(b"begincmap 1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
                        b"1 beginbfrange\n%s\nendbfrange\nendcmap" % table)
    font = DictionaryObject({NameObject(f"/{key}"): NameObject(f"/{value}") for key, value in {
        "Type": "Font", "Subtype": "Type0", "BaseFont": "GlyphLessFont", "Encoding": "Identity-H"}.items()})
    font[NameObject("/ToUnicode")] = characters
    names = DictionaryObject({NameObject("/f-0-0"): font, NameObject("/f-0-1"): font})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): names})
    page[NameObject("/Contents")] = content
    return page


def test_table_that_changes_nothing_is_not_read(monkeypatch):
    page = recognized_page("Übertrag 47,11 €", b"<0000> <FFFF> <0000>")
    before = page.extract_text()
    monkeypatch.setattr(pypdf._cmap, "parse_bfrange", lambda *args: pytest.fail("pypdf reads the table"))
    assert extract_page_text(page) == before == "Übertrag 47,11 €"
    # Viewers need the table to find and copy text if the page is saved.
    assert b"<FFFF> <0000>" in page["/Resources"]["/Font"]["/f-0-0"]["/ToUnicode"].get_data()


def test_table_that_changes_characters_is_used():
    assert extract_page_text(recognized_page("HAL 8", b"<0000> <FFFE> <0001>")) == "IBM!9"
