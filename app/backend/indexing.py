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
from datetime import datetime

import whoosh.codec.whoosh3
import whoosh.columns
import whoosh.filedb.structfile
import whoosh.formats
import whoosh.index
from PyPDF2 import PdfReader
from whoosh.fields import ID, STORED, TEXT, Schema

logger = logging.getLogger(__name__)

# Bump whenever the schema, its analyzers or the extracted fields change: a
# remote worker with a different value builds incompatible indexes and is
# refused by the server. Fields that only the server writes, such as
# CLOUD_FILE_CHECKSUM_FIELD, do not count: a worker never indexes cloud documents.
INDEX_FORMAT_VERSION = 1

# The MD5 checksum (the one Google Drive reports) of the cloud file that a cloud
# document was indexed from. It is written in the same commit as the document, so
# it always describes the indexed content. Documents of uploaded PDFs, and cloud
# documents indexed by older versions, do not have it.
CLOUD_FILE_CHECKSUM_FIELD = "file_md5"


def create_index_schema():
    return Schema(
        id=ID(stored=True, unique=True),  # Use the content hash as a unique identifier
        title=TEXT(stored=True),
        path=TEXT(stored=True),
        content=TEXT(stored=True),
        years=TEXT(stored=True),
        file_md5=STORED(),
    )


def open_index(index_dir):
    """
    Opens an existing index. An index created by an older version gets the stored
    fields added since then, so documents written to it keep them.
    """
    ix = whoosh.index.open_dir(index_dir)
    if CLOUD_FILE_CHECKSUM_FIELD in ix.schema.names():
        return ix
    schema = copy.deepcopy(ix.schema)
    schema.add(CLOUD_FILE_CHECKSUM_FIELD, STORED())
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
                              ("copy_reg", "_reconstructor")):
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
    return isinstance(error, KeyError) and str(error).strip("'\"") == "/Pages"


def format_pdf_read_error(error):
    if is_missing_pdf_pages_error(error):
        return PDF_MISSING_PAGES_MESSAGE
    return str(error) or error.__class__.__name__


def pdf_missing_readable_page_tree(file_path):
    try:
        reader = PdfReader(file_path)
        len(reader.pages)
        return False
    except Exception as e:
        return is_missing_pdf_pages_error(e)


def searchable_title_text(file_title):
    return re.sub(r"[_\W]+", " ", file_title or "", flags=re.UNICODE).strip()


def build_index_document(file_path, file_title, indexed_path=None, document_id=None, allow_metadata_only=False):
    """
    Extracts searchable fields for a PDF before writing them into Whoosh.

    The document id is the hash of the extracted page texts (`calculate_text_hash`).
    It is computed from the same extraction, so each PDF is parsed only once.
    """
    all_years = set()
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
            content = page.extract_text() or ""
        except Exception as e:
            logger.warning(f"Text extraction failed on page {page_num + 1} of {file_path}: {e}")
            content = ""  # fallback so indexing continues
        all_content.append(content)
        all_years.update(extract_years_from_text(content))
        if not hash_complete:
            text_hash.update(content.encode("utf-8", errors="replace"))

    all_years.update(extract_years_from_title(file_title))
    content_parts = list(all_content)
    for title_text in (file_title, searchable_title_text(file_title)):
        if title_text and title_text not in content_parts:
            content_parts.append(title_text)
    full_content = "\n".join(content_parts)
    if metadata_only:
        try:
            content_hash = calculate_file_hash(file_path)
        except Exception:
            content_hash = hashlib.sha256(file_title.encode("utf-8", errors="replace")).hexdigest()
    else:
        content_hash = text_hash.hexdigest()

    return {
        "id": document_id or content_hash,
        "title": file_title,
        "path": indexed_path or file_path,
        "content": full_content,
        "years": ",".join(map(str, sorted(all_years))),
        "content_hash": content_hash,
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
                content = page.extract_text() or ""
                hash_sha256.update(content.encode("utf-8", errors="replace"))
            except Exception as e:
                logger.warning(f"Failed to extract text from page {i + 1} in {file_path}: {e}")
    except Exception as e:
        logger.error(f"Error extracting text or size for hash calculation: {e}")
    return hash_sha256.hexdigest()
