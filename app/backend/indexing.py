"""
Index schema and PDF text extraction.

Shared by the backend and by remote index workers (`remote_worker.py`), so this
module must not import the Flask app or anything with import-time side effects.
"""
import copy
import hashlib
import io
import logging
import pickle
import re
import types
import unicodedata
from datetime import date, datetime

import whoosh.codec.whoosh3
import whoosh.columns
import whoosh.filedb.structfile
import whoosh.formats
import whoosh.index
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from pypdf.generic import NameObject
from whoosh.analysis import LowercaseFilter, RegexTokenizer
from whoosh.fields import ID, KEYWORD, STORED, TEXT, Schema

logger = logging.getLogger(__name__)

# Bump whenever the schema, its analyzers or the extracted fields change: a
# remote worker with a different value builds incompatible indexes and is
# refused by the server. Fields that only the server writes, such as
# CLOUD_FILE_CHECKSUM_FIELD, do not count: a worker never indexes cloud documents.
INDEX_FORMAT_VERSION = 3

# The MD5 checksum (the one Google Drive reports) of the cloud file that a cloud
# document was indexed from. It is written in the same commit as the document, so
# it always describes the indexed content. Documents of uploaded PDFs, and cloud
# documents indexed by older versions, do not have it.
CLOUD_FILE_CHECKSUM_FIELD = "file_md5"


# Content and title use the same positions. Numeric tokens keep dotted dates
# and decimals together, even with a thousands separator before the cents. The
# limit of these groups keeps the time linear: a page can be one long row of
# them. It is far above every real number, and plain digits have no limit.
TOKEN_PATTERN = (
    r"(?<![^\W_])(?:\d{1,3}(?:[,.'’]\d{3}){1,40}[.,]\d{2}|"
    r"\d+(?:\.\d+)+(?:,\d{2})?|\d+,\d{2})(?![^\W_])|[^\W_]+"
)
RECALL_FIELDS = {"content": "content_recall", "title": "title_recall"}
PAGE_ENDS_FIELD = "page_ends"
FILE_HASH_FIELD = "file_sha256"
TEXT_GROUP_FIELD = "text_group"


def text_analyzer(pattern=TOKEN_PATTERN):
    return RegexTokenizer(pattern) | LowercaseFilter()


# An index keeps the analyzer that it was created with. This one had no limit.
_UNLIMITED_ANALYZER = text_analyzer(TOKEN_PATTERN.replace("{1,40}", "+"))


def create_index_schema(version=INDEX_FORMAT_VERSION):
    fields = {
        "id": ID(stored=True, unique=True),
        "title": TEXT(stored=True),
        "path": TEXT(stored=True),
        "content": TEXT(stored=True),
        "years": TEXT(stored=True),
        CLOUD_FILE_CHECKSUM_FIELD: STORED(),
    }
    if version in (2, 3):
        for field in RECALL_FIELDS:
            fields[field] = TEXT(stored=True, analyzer=text_analyzer())
        for field in RECALL_FIELDS.values():
            fields[field] = KEYWORD()
        fields[PAGE_ENDS_FIELD] = STORED()
    elif version != 1:
        raise ValueError(f"Unknown index format: {version}")
    if version == 3:
        fields[FILE_HASH_FIELD] = STORED()
        fields[TEXT_GROUP_FIELD] = ID(stored=True, sortable=True)
    return Schema(**fields)


def has_search_v2(schema):
    return all(field in schema for field in RECALL_FIELDS.values())


_SEARCH_CHARACTERS = str.maketrans({
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi",
    "\ufb04": "ffl", "\ufb05": "st", "\ufb06": "st",
    "\u00ad": None, "\u200b": None, "\u2060": None, "\ufeff": None,
    "\u00a0": " ", "\u202f": " ", "\u2007": " ",
})
_GERMAN_SPELLING = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_PDF_EXTENSION = re.compile(r"\.pdf$", re.IGNORECASE)
_LINE_HYPHEN_END = re.compile(r"-[ \t]*\r?\n")
_LINE_HYPHEN = re.compile(r"(?<![\w-])([^\W\d_]{3,})-[ \t]*\r?\n[ \t]*([^\W\d_]{3,})(?![\w-])")
# Common continuations of a split word. Short parts, capitalized continuations,
# punctuation inside identifiers, and blank lines are deliberately left alone.
_LINE_CONTINUATIONS = frozenset({
    "cite", "cites", "dung", "dungen", "fication", "fications", "gung", "gungen", "keit", "keiten",
    "lung", "lungen", "ment", "ments", "mation", "nung", "nungen", "rung",
    "rungen", "sion", "sions", "tion", "tions", "tung", "tungen",
})
# Full compounds only. Add attested forms here with the terms each should
# retrieve, and add positive and near-miss cases to the search tests.
_COMPOUND_TERMS = {
    **{prefix + "versicherung": ("versicherung",) for prefix in (
        "haftpflicht", "hausrat", "kranken", "lebens", "pflege", "renten", "unfall",
    )},
    "versicherungsbeitrag": ("versicherung", "beitrag"),
    "versicherungsbeiträge": ("versicherung", "beiträge"),
    "versicherungsnummer": ("versicherung", "nummer"),
    "versicherungsvertrag": ("versicherung", "vertrag"),
}
_RECALL_WORD = re.compile(
    r"(?<![^\W_])[^\W\d_]*(?:[äöüß]|versicherung)[^\W\d_]*(?![^\W_])",
    re.IGNORECASE,
)


def normalize_search_text(text):
    return text if text.isascii() else unicodedata.normalize("NFC", text.translate(_SEARCH_CHARACTERS))


def german_spelling(word):
    return word.translate(_GERMAN_SPELLING)


def join_search_lines(text, components):
    if not _LINE_HYPHEN_END.search(text):
        return text

    def join(match):
        left, right = match.groups()
        if right not in _LINE_CONTINUATIONS:
            return match.group()
        components.update((left.lower(), right))
        return left + right

    return _LINE_HYPHEN.sub(join, text)


def recall_words(text, components):
    for match in _RECALL_WORD.finditer(text):
        word = match.group().lower()
        spelling = german_spelling(word)
        if spelling != word:
            components.add(spelling)
        for part in _COMPOUND_TERMS.get(word, ()):
            components.add(part)
            components.add(german_spelling(part))
    return " ".join(sorted(components))


def indexed_title(title):
    return normalize_search_text(_PDF_EXTENSION.sub("", title))


# Date shapes are validated against the calendar. Limit numeric patterns to
# whole values so a longer identifier cannot supply a date.
_NUMERIC_DATES = re.compile(
    r"(?<![\w./-])(?:(?P<iso_year>\d{4})-(?P<iso_month>\d{2})-(?P<iso_day>\d{2})"
    r"|(?P<day>\d{1,2})(?P<separator>[./-])(?P<month>\d{1,2})(?P=separator)(?P<year>\d{4}))"
    r"(?!\w|[./-]\d)"
)
_MONTH_NAMES = (
    "januar january jan", "februar february feb", "märz maerz march mär mrz mar",
    "april apr", "mai may", "juni june jun", "juli july jul", "august aug",
    "september sept sep", "oktober october okt oct", "november nov", "dezember december dez dec",
)
_MONTHS = {name: month for month, names in enumerate(_MONTH_NAMES, 1) for name in names.split()}
_MONTH_PATTERN = "|".join(sorted(_MONTHS, key=lambda name: (-len(name), name)))
_NAMED_DATES = re.compile(
    rf"\b(?:(?P<day>\d{{1,2}})\.?\s+(?P<month>{_MONTH_PATTERN})\.?\s+"
    rf"|(?P<first_month>{_MONTH_PATTERN})\.?\s+(?P<last_day>\d{{1,2}}),?\s+)"
    r"(?P<year>\d{4})(?!\w|[./-]\d)",
    re.IGNORECASE,
)
_EXPLICIT_YEAR = re.compile(r"(?<![^\W_])(?:19|20)[0-9]{2}(?![^\W_])")


def search_years(pages, title):
    # Retain the legacy filename conventions (RE2024, Steuer.22), as
    # well as explicit four-digit years outside the legacy date window.
    years = set(_EXPLICIT_YEAR.findall(title))
    years.update(str(year) for year in extract_years_from_title(title))

    def add(year, month, day):
        try:
            parsed = date(int(year), int(month), int(day))
        except ValueError:
            return
        years.add(f"{parsed.year:04d}")

    for text in pages:
        for match in _NUMERIC_DATES.finditer(text):
            if match["iso_year"]:
                add(match["iso_year"], match["iso_month"], match["iso_day"])
            elif match["separator"] == "/" and int(match["month"]) > 12:
                add(match["year"], match["day"], match["month"])  # Unambiguous US month/day.
            else:
                add(match["year"], match["month"], match["day"])
        for match in _NAMED_DATES.finditer(text):
            # IGNORECASE also matches dotless and dotted I in names like April.
            name = (match["month"] or match["first_month"]).casefold()
            month = _MONTHS.get(name.replace("ı", "i").replace("i\u0307", "i"))
            if month is not None:
                add(match["year"], month, match["day"] or match["last_day"])
    return ",".join(sorted(years))


def document_pages(document):
    """Recover PDF text from the stored content without reading the PDF again."""
    content = document["content"]
    if PAGE_ENDS_FIELD in document:
        start = 0
        for offset in document[PAGE_ENDS_FIELD].split(","):
            end = int(offset)
            yield content[start:end]
            start = end + 1  # newline inserted between pages
        return

    # v1 appended two filename representations to the stored content. When
    # both are recognizable, remove them from the document-body projection.
    title = document["title"]
    title_variants = f"{title}\n{searchable_title_text(title)}"
    yield "" if content == title_variants else content.removesuffix("\n" + title_variants)


def index_document_for_schema(ix, document):
    """Project a freshly extracted document or stored originals onto this schema."""
    schema = ix.schema
    fields = {name: value for name, value in document.items() if name in schema}
    if not has_search_v2(schema):
        return fields

    title = indexed_title(fields["title"])
    components = set()
    raw_pages = list(document_pages(document))
    if TEXT_GROUP_FIELD in schema:
        # Empty text gives no evidence that two scans show the same document.
        text = "\n".join(raw_pages)
        fields[TEXT_GROUP_FIELD] = ""
        if text.strip():
            fields[TEXT_GROUP_FIELD] = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
        fields.setdefault(FILE_HASH_FIELD, "")
    pages = [join_search_lines(normalize_search_text(page), components) for page in raw_pages]
    content = "\n".join(pages)
    fields.update(
        title=title,
        content=content,
        years=search_years(pages, title),
        _stored_title=document["title"],
        _stored_content=document["content"],
    )
    for name, text, parts in (("title", title, set()), ("content", content, components)):
        alternatives = recall_words(text, parts)
        if alternatives:
            fields[RECALL_FIELDS[name]] = alternatives
    return fields


def open_index(index_dir):
    """
    Opens an existing index. An index created by an older version gets the stored
    fields added since then, so documents written to it keep them, and the
    current limit for groups of digits.
    """
    ix = whoosh.index.open_dir(index_dir)
    unlimited = [name for name, field in ix.schema.items() if field.analyzer == _UNLIMITED_ANALYZER]
    if CLOUD_FILE_CHECKSUM_FIELD in ix.schema and not unlimited:
        return ix
    schema = copy.deepcopy(ix.schema)
    if CLOUD_FILE_CHECKSUM_FIELD not in schema:
        schema.add(CLOUD_FILE_CHECKSUM_FIELD, STORED())
    for name in unlimited:
        schema[name].analyzer = text_analyzer()
    return whoosh.index.open_dir(index_dir, schema=schema)


# Whoosh stores pickles in its index files, and unpickling can run any code the
# file names. Index files may come from a remote worker, so only the classes an
# index really contains can be loaded.
_SAFE_PICKLE_MODULES = ("whoosh.analysis.", "whoosh.codec.whoosh3", "whoosh.fields", "whoosh.formats")
_SAFE_PICKLE_BUILTINS = {"bytearray": bytearray, "frozenset": frozenset, "int": int, "object": object, "set": set}


def _latin1_bytes(text, encoding="latin1"):
    """How pickle protocol 2 stores bytes: `_codecs.encode(text, "latin1")`."""
    if encoding != "latin1":
        raise pickle.UnpicklingError("Unexpected encoding in index file")
    return text.encode("latin1")


class IndexUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        if module in ("builtins", "__builtin__") and name in _SAFE_PICKLE_BUILTINS:
            return _SAFE_PICKLE_BUILTINS[name]
        if (module, name) == ("_codecs", "encode"):
            return _latin1_bytes
        if (module, name) in (("re", "_compile"), ("collections", "defaultdict"), ("copyreg", "_reconstructor"),
                              ("copy_reg", "_reconstructor"), ("whoosh.columns", "VarBytesColumn")):
            return super().find_class(module, name)
        if "." not in name and module.startswith(_SAFE_PICKLE_MODULES):
            found = super().find_class(module, name)
            # Classes defined there only, not functions or imported names.
            if isinstance(found, type) and found.__module__.startswith(_SAFE_PICKLE_MODULES):
                return found
        raise pickle.UnpicklingError(f"Index file contains an unexpected object: {module}.{name}")


def _load_index_pickle(file):
    return IndexUnpickler(file).load()


def _loads_index_pickle(data):
    return IndexUnpickler(io.BytesIO(data)).load()


def restrict_index_unpickling():
    """Make Whoosh load index files through `IndexUnpickler` in this process."""
    for module in (whoosh.codec.whoosh3, whoosh.columns, whoosh.formats):
        module.loads = _loads_index_pickle
    whoosh.filedb.structfile.load_pickle = _load_index_pickle
    whoosh.index.pickle = types.SimpleNamespace(
        loads=_loads_index_pickle, dumps=pickle.dumps, PicklingError=pickle.PicklingError,
    )
    # Loaders for index formats older than Whoosh 2.x use their own unpickler.
    whoosh.index.toc_loaders = {}


def calculate_file_hash(file_path, chunk_size=1024 * 1024):
    hash_sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            hash_sha256.update(chunk)
    return hash_sha256.hexdigest()


def calculate_file_md5(file_path, chunk_size=1024 * 1024):
    hash_md5 = hashlib.md5(usedforsecurity=False)
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()


def extract_years_from_text(text):
    """
    Extracts years from various date formats in the given text.
    Handles numeric formats, German full and abbreviated month names.
    """
    # Numeric date formats: DD.MM.YYYY, DD-MM-YYYY, DD/MM/YYYY
    numeric_date_pattern = r'\b\d{1,2}[./-]\d{1,2}[./-](\d{4})\b'

    # German full month names: e.g., 1. Januar 2024
    german_full_month_pattern = r'\b\d{1,2}\.\s+(Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember)\s+(\d{4})\b'

    # German abbreviated month names: e.g., 1. Jan 2024
    german_abbreviated_month_pattern = r'\b\d{1,2}\.\s+(Jan|Feb|Mär|Apr|Mai|Jun|Jul|Aug|Sep|Okt|Nov|Dez)\s+(\d{4})\b'

    # Extract years from numeric date formats
    numeric_years = re.findall(numeric_date_pattern, text)

    # Extract years from German full month formats
    german_full_month_years = [match[1] for match in re.findall(german_full_month_pattern, text)]

    # Extract years from German abbreviated month formats
    german_abbreviated_month_years = [match[1] for match in re.findall(german_abbreviated_month_pattern, text)]

    # Combine and deduplicate all extracted years
    all_years = set(numeric_years + german_full_month_years + german_abbreviated_month_years)

    # Convert all years to integers and sort
    return sorted(int(year) for year in all_years)


def extract_years_from_title(file_title):
    """
    Extracts valid years from the file title, including four-digit years and
    two-digit years preceded by a period (e.g., .12 maps to 2012 if within range).
    Only includes years within the last 24 years, starting from the current year.
    Deduplicates the extracted years.
    """
    # Calculate the range of valid years
    current_year = datetime.now().year
    earliest_year = current_year - 24

    # Regex to match 4-digit years
    year_pattern_4digit = r'(?<!\d)(?:19|20)\d{2}(?!\d)'

    # Regex to match two-digit years preceded by a "."
    year_pattern_2digit = r'\.\d{2}\b'

    # Find all four-digit years
    four_digit_years = re.findall(year_pattern_4digit, file_title)

    # Find all two-digit years preceded by a "."
    two_digit_years = re.findall(year_pattern_2digit, file_title)
    two_digit_years = [int(year[1:]) for year in two_digit_years]  # Remove leading "."

    # Convert two-digit years to four-digit years
    converted_two_digit_years = [
        year + 2000 for year in two_digit_years if earliest_year <= year + 2000 <= current_year
    ]

    # Filter and deduplicate valid four-digit years
    valid_four_digit_years = [
        int(year) for year in four_digit_years if earliest_year <= int(year) <= current_year
    ]

    # Combine and deduplicate all valid years
    all_valid_years = sorted(set(valid_four_digit_years + converted_two_digit_years))

    return all_valid_years


PDF_MISSING_PAGES_MESSAGE = (
    "PDF has no readable page tree (/Pages); it may be malformed or not a standard page-based PDF"
)


def is_missing_pdf_pages_error(error):
    return isinstance(error, (KeyError, PdfReadError)) and "/Pages" in str(error)


def format_pdf_read_error(error):
    if is_missing_pdf_pages_error(error):
        return PDF_MISSING_PAGES_MESSAGE
    return str(error) or error.__class__.__name__


def pdf_missing_readable_page_tree(file_path):
    try:
        with open(file_path, "rb") as source:  # With the path, pypdf loads the whole file.
            len(PdfReader(source).pages)
        return False
    except Exception as e:
        return is_missing_pdf_pages_error(e)


# Gaps in thousandths of the font size. Thin spaces within a number are smaller than
# the first limit. Spaced-out characters, also in the boxes of a form, stay below the
# second, unlike the columns of a table. pypdf takes 0.475 times the width of a space,
# an argument of extract_text, as the smallest gap that is a space.
_THIN_GAP, _WIDE_GAP = (round(limit / 0.475) for limit in (210, 950))
_NUMBER_GAP = re.compile(r"\d[.,/'’-]? [.,/'’-]?\d")
_SPACED_OUT = re.compile(r"(?<!\S)\w \w \w(?!\S)")
# The invisible font of Tesseract has a table that translates each of the 65,536
# characters to itself. pypdf reads it again for every page, and that takes 15 times as
# long as the text. Without the table, it takes the characters as they are.
_IDENTITY_TABLE = re.compile(rb"beginbfrange\s*<0000>\s*<FFFF>\s*<0000>\s*endbfrange", re.IGNORECASE)


def _fonts_with_identity_table(page):
    fonts = {}  # A font can have several names on a page.
    try:
        for font in page["/Resources"]["/Font"].values():
            font = font.get_object()
            if font.get("/Encoding") == "/Identity-H" and "/ToUnicode" in font:
                table = font["/ToUnicode"].get_data()
                if table.count(b"beginbf") == 1 and _IDENTITY_TABLE.search(table):
                    fonts[id(font)] = font
    except Exception:
        pass  # Damaged, or without fonts. pypdf knows what to do with such a page.
    return fonts.values()


def has_searchable_text(text):
    """Match letters and numbers that can contribute to the search index."""
    return any(char.isalnum() for char in text)


def extract_page_text(page):
    """
    The text of a PDF page. pypdf also returns a space for a small gap, so that nobody
    would find the number `12 345 678` or `4 7 1 1 0 8`. Where the text could contain
    such a value, read the page again without these gaps to see what belongs together.
    """
    tables = [(font, font.pop("/ToUnicode")) for font in _fonts_with_identity_table(page)]
    try:
        text = page.extract_text() or ""
        if _NUMBER_GAP.search(text) or _SPACED_OUT.search(text):
            text = _close_gaps(text, page.extract_text(space_width=_THIN_GAP) or "", in_numbers=True)
        if _SPACED_OUT.search(text):
            text = _close_gaps(text, page.extract_text(space_width=_WIDE_GAP) or "", in_numbers=False)
        return text
    finally:
        for font, table in tables:  # The caller may save the page, and viewers need the table.
            font[NameObject("/ToUnicode")] = table


def _close_gaps(text, wide, in_numbers):
    """Remove the spaces that split a value in `text` and that `wide` does not have."""
    places = [place for place, char in enumerate(text) if not char.isspace()]
    words = wide.split()
    if "".join(words) != "".join(text[place] for place in places):
        return text
    closed = set()
    start = 0
    for word in words:
        word_places = places[start:start + len(word)]
        start += len(word)
        gaps = [place + 1 for place, after in zip(word_places, word_places[1:]) if after == place + 2]
        # In spaced-out print most characters stand alone. Kerning can join a few of them.
        if sum(map(str.isalnum, word)) >= 5 and 3 * len(gaps) >= 2 * (len(word) - 1):
            closed.update(gaps)
        elif in_numbers:
            closed.update(gap for gap in gaps if _NUMBER_GAP.search(text, max(gap - 2, 0), gap + 3))
    return "".join(char for place, char in enumerate(text) if place not in closed or char != " ")


def searchable_title_text(file_title):
    return re.sub(r"[_\W]+", " ", file_title or "", flags=re.UNICODE).strip()


def build_index_document(
    file_path, file_title, indexed_path=None, document_id=None, allow_metadata_only=False,
    *, byte_identity=False, file_hash=None,
):
    """
    Extracts searchable fields for a PDF before writing them into Whoosh.

    New standalone indexes use the hash of the PDF bytes as the document ID.
    Legacy indexes use the hash of the extracted page texts. Cloud callers
    pass their own document ID and the original file hash when indexing OCR.
    """
    all_content = []
    metadata_only = False

    try:
        reader = PdfReader(file_path)
        page_count = len(reader.pages)
    except Exception as e:
        if allow_metadata_only and is_missing_pdf_pages_error(e):
            logger.warning(
                "Indexing PDF without page content because its page tree is unreadable: %s: %s",
                file_path,
                format_pdf_read_error(e),
            )
            reader = None
            page_count = 0
            metadata_only = True
        else:
            raise RuntimeError(f"Unable to read PDF pages: {format_pdf_read_error(e)}") from e

    text_hash = hashlib.sha256()
    # `calculate_text_hash` stops at the first page that cannot be loaded at all
    # (text extraction errors only skip that page); the same rule keeps ids stable.
    hash_complete = False
    for page_num in range(page_count):
        try:
            page = reader.pages[page_num]
        except Exception as e:
            logger.warning(f"Text extraction failed on page {page_num + 1} of {file_path}: {e}")
            all_content.append("")
            hash_complete = True
            continue
        try:
            content = extract_page_text(page)
        except Exception as e:
            logger.warning(f"Text extraction failed on page {page_num + 1} of {file_path}: {e}")
            content = ""  # fallback so indexing continues
        all_content.append(content)
        if not hash_complete:
            text_hash.update(content.encode("utf-8", errors="replace"))

    if metadata_only:
        try:
            content_hash = file_hash or calculate_file_hash(file_path)
        except Exception:
            content_hash = hashlib.sha256(file_title.encode("utf-8", errors="replace")).hexdigest()
    else:
        content_hash = text_hash.hexdigest()

    if byte_identity and not file_hash:
        file_hash = calculate_file_hash(file_path)

    return index_document_from_pages(
        all_content, file_title, indexed_path or file_path,
        document_id or (file_hash if byte_identity else content_hash), file_hash, content_hash=content_hash,
    )


def index_document_from_pages(pages, file_title, file_path, document_id, file_hash, *, content_hash=None):
    """Build the same search fields from page text already extracted or recognized."""
    if content_hash is None:
        digest = hashlib.sha256()
        for page in pages:
            digest.update(page.encode("utf-8", errors="replace"))
        content_hash = digest.hexdigest()
    all_years = set()
    for page in pages:
        all_years.update(extract_years_from_text(page))
    all_years.update(extract_years_from_title(file_title))
    content_parts = list(pages)
    for title_text in (file_title, searchable_title_text(file_title)):
        if title_text and title_text not in content_parts:
            content_parts.append(title_text)
    full_content = "\n".join(content_parts)
    offset = 0
    page_ends = []
    for page in pages or [""]:
        offset += len(page)
        page_ends.append(str(offset))
        offset += 1
    return {
        "id": document_id,
        "title": file_title,
        "path": file_path,
        "content": full_content,
        PAGE_ENDS_FIELD: ",".join(page_ends),
        "years": ",".join(map(str, sorted(all_years))),
        "content_hash": content_hash,
        FILE_HASH_FIELD: file_hash or "",
    }


def calculate_text_hash(file_path):
    """
    Calculate a hash based on the extracted text content and the file size of a PDF.
    """
    hash_sha256 = hashlib.sha256()
    try:
        reader = PdfReader(file_path)
        for i, page in enumerate(reader.pages):
            try:
                if not hasattr(page, "extract_text"):
                    logger.warning(f"Skipping non-standard page object at index {i} in {file_path}")
                    continue
                content = extract_page_text(page)
                hash_sha256.update(content.encode("utf-8", errors="replace"))
            except Exception as e:
                logger.warning(f"Failed to extract text from page {i + 1} in {file_path}: {e}")
    except Exception as e:
        logger.error(f"Error extracting text or size for hash calculation: {e}")
    return hash_sha256.hexdigest()
