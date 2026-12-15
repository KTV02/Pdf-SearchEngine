"""Literal search and bounded recall over the opened Whoosh schema."""
import logging
import re
import time
from collections import OrderedDict
from copy import copy
from itertools import islice

from whoosh.collectors import CollapseCollector, TimeLimit, TimeLimitCollector, WrappingCollector
from whoosh.matching.wrappers import FilterMatcher
from whoosh.fields import Schema
from whoosh.qparser import QueryParser
from whoosh.qparser.plugins import MultifieldPlugin, PhrasePlugin
from whoosh.query import And, AndNot, ConstantScoreQuery, NullQuery, Or, Phrase, Term
from whoosh.query.wrappers import WrappingQuery
from whoosh.support.levenshtein import distance

from indexing import (
    FILE_HASH_FIELD, PAGE_ENDS_FIELD, RECALL_FIELDS, TEXT_GROUP_FIELD, document_pages, german_spelling, has_search_v2,
    indexed_title, join_search_lines, normalize_search_text,
)

logger = logging.getLogger(__name__)


def build_exact_value_matcher(value, min_runs=2, max_words_between=0, allow_spaces_in_value=False):
    """
    Return a function that tells whether a text contains the value `value` (such
    as `re-2024-00123` or `1.234,56`) as a whole: the same word runs, separated
    only by punctuation, and not continued by another number on either side, so
    `RE-123` is not found in `RE-123-4` or `2-RE-123`. Words next to it are fine
    (`Nr.:RE-123`). Returns None if the value has fewer than `min_runs` word runs.

    A value with whitespace (a quoted phrase such as `Rechnung RE-123`) must
    appear as a whole: its words in order, separated by whitespace or punctuation
    (`Rechnung:RE-123` matches too). The "no number before/after" rule applies at
    the ends of the phrase only where the phrase itself starts or ends with a
    number, so `2024-12-11-Rechnung RE-123` matches `Rechnung RE-123`.
    `max_words_between` allows that many other words between the phrase words
    (for proximity searches such as `"Rechnung RE-123"~3`).
    `allow_spaces_in_value` also accepts whitespace between the parts of a value
    (`RE 2024 00123` or the OCR spacing `RE - 2024 - 00123` for `RE-2024-00123`).
    """
    chunk_runs = [runs for runs in (re.findall(r"\w+", chunk) for chunk in (value or "").split()) if runs]
    if not chunk_runs or sum(len(runs) for runs in chunk_runs) < min_runs:
        return None
    separator = r"[^\w]+"
    if max_words_between:
        separator = rf"[^\w]+(?:\w+[^\w]+){{0,{int(max_words_between)}}}"
    part_separator = r"[^\w]+" if allow_spaces_in_value else r"[^\w\s]+"
    body = separator.join(
        part_separator.join(re.escape(run) for run in runs) for runs in chunk_runs
    )
    check_start = any(VALUE_DIGIT_PATTERN.search(run) for run in chunk_runs[0])
    check_end = any(VALUE_DIGIT_PATTERN.search(run) for run in chunk_runs[-1])
    end_guard = r"(?!\w|[^\w\s]+\w*\d)" if check_end else r"(?!\w)"
    pattern = re.compile(rf"(?<!\w){body}{end_guard}", re.IGNORECASE)

    def is_word_char(char):
        return char.isalnum() or char == "_"

    def preceded_by_number(text, start):
        # Skip punctuation directly before the match, then look at the whole word
        # before it. `(?<!\w)` already excludes a word char right at the start.
        index = start
        while index > 0 and not is_word_char(text[index - 1]) and not text[index - 1].isspace():
            index -= 1
        if index == start:
            return False
        while index > 0 and is_word_char(text[index - 1]):
            index -= 1
            if VALUE_DIGIT_PATTERN.match(text, index):
                return True
        return False

    def contains(text):
        text = text or ""
        # Search again one character after each rejected start instead of using
        # finditer, which would skip an occurrence overlapping a rejected one.
        match = pattern.search(text)
        while match:
            if not check_start or not preceded_by_number(text, match.start()):
                return True
            match = pattern.search(text, match.start() + 1)
        return False

    return contains


VALUE_DIGIT_PATTERN = re.compile(r"\d")


# From this many digits on, a value counts as a long number (invoice, customer or
# contract number, date) and is only matched exactly. Shorter values such as
# amounts also find near variants.
LONG_NUMBER_MIN_DIGITS = 7


# Amounts such as `12.345,67`, `1,234,567.89` or `12345,67` (optionally with a
# sign or currency symbol) are not identifiers: they get near variants like any
# other amount, however many digits they have.
AMOUNT_PATTERN = re.compile(r"[+-]?(?:\d{1,3}(?:[.,'’]\d{3})+|\d+)[.,]\d{2}")


def is_amount(value):
    return AMOUNT_PATTERN.fullmatch((value or "").strip().strip("€$£").strip()) is not None


def is_long_number(value):
    """An identifier, date or other value with at least 7 digits; not an amount."""
    return (
        len(VALUE_DIGIT_PATTERN.findall(value or "")) >= LONG_NUMBER_MIN_DIGITS
        and not is_amount(value)
    )


def query_has_long_number(query_str):
    """Whether any word of a search query is a long number, ignoring query syntax."""
    for chunk in (query_str or "").split():
        chunk = re.sub(r"\^[\d.]+$", "", re.sub(r"^\w+:", "", chunk)).strip('()"+-~')
        if is_long_number(chunk):
            return True
    return False


class VerifiedDocnums:
    """Set-like view: a document is "in" it if its stored field contains the value."""

    def __init__(self, searcher, contains, fieldname):
        self._searcher = searcher
        self._contains = contains
        self._fieldname = fieldname
        self._cache = {}

    def __contains__(self, docnum):
        if docnum not in self._cache:
            stored = recent_stored_fields(self._searcher, docnum)
            if has_search_v2(self._searcher.schema):
                parts = document_pages(stored) if self._fieldname == "content" else (stored["title"],)
                text = "\n".join(join_search_lines(normalize_search_text(part), set()) for part in parts)
                text = text.replace("_", "-")
            else:
                text = stored.get(self._fieldname)
            self._cache[docnum] = self._contains(text)
        return self._cache[docnum]


RECENT_STORED_FIELDS_LIMIT = 16


def recent_stored_fields(searcher, docnum):
    """
    Stored fields with a small per-searcher cache: the title and the content check
    of one long number (and several numbers in one query) look at the same
    document right after each other, so it is read only once.
    """
    cache = getattr(searcher, "_pdfsearch_recent_stored_fields", None)
    if cache is None:
        cache = OrderedDict()
        searcher._pdfsearch_recent_stored_fields = cache
    if docnum in cache:
        cache.move_to_end(docnum)
        return cache[docnum]
    stored = searcher.stored_fields(docnum)
    cache[docnum] = stored
    if len(cache) > RECENT_STORED_FIELDS_LIMIT:
        cache.popitem(last=False)
    return stored


class ExactValueFilterMatcher(FilterMatcher):
    # Block-quality skipping would move the child past the filter.
    def supports_block_quality(self):
        return False


class ExactValueQuery(WrappingQuery):
    """
    Matches what `child` (the index query for a long number) matches, but only in
    documents whose stored field contains the exact value: the index drops
    one-character tokens, so `RE-2024-1-00123` would otherwise also match
    `RE-2024-2-00123`. Documents are checked lazily, so inside an AND only the
    documents that also match the other parts are read. Scores stay the child's.
    """

    def __init__(self, child, value, fieldname, max_words_between=0, search_v2=False):
        WrappingQuery.__init__(self, child)
        self.value = value
        self.fieldname = fieldname
        self.max_words_between = max_words_between
        self.search_v2 = search_v2
        self._contains = build_exact_value_matcher(
            value.replace("_", "-") if search_v2 else value, min_runs=1, max_words_between=max_words_between, allow_spaces_in_value=True
        )

    def __repr__(self):
        return f"{self.__class__.__name__}({self.child!r}, {self.value!r}, {self.fieldname!r})"

    # Whoosh reads `boost` on every child when it flattens nested groups
    # (`rechnung OR 4711815`); WrappingQuery has none, so use the child's.
    @property
    def boost(self):
        return getattr(self.child, "boost", 1.0)

    @boost.setter
    def boost(self, value):
        self.child.boost = value

    def __eq__(self, other):
        return (
            other.__class__ is self.__class__
            and self.child == other.child
            and self.value == other.value
            and self.fieldname == other.fieldname
            and self.max_words_between == other.max_words_between
            and self.search_v2 == other.search_v2
        )

    def __hash__(self):
        return hash((self.__class__.__name__, self.child, self.value, self.fieldname, self.max_words_between, self.search_v2))

    def _rewrap(self, child):
        if child is NullQuery:
            return child
        return self.__class__(child, self.value, self.fieldname, self.max_words_between, self.search_v2)

    def normalize(self):
        # WrappingQuery does not normalize its child (a one-word Phrase must
        # become a Term, e.g. on fields without positions).
        return self._rewrap(self.child.normalize())

    def matcher(self, searcher, context=None):
        matcher = self.child.matcher(searcher, context)
        if not matcher.is_active():
            return matcher
        return ExactValueFilterMatcher(matcher, VerifiedDocnums(searcher, self._contains, self.fieldname))


def with_legacy_pdf_suffix(query, fieldname, words, slop=1):
    """The v1 analyzer can store a number and its PDF extension as one token."""
    if not words:
        return query
    suffix = textual_query(fieldname, [*words[:-1], words[-1] + ".pdf"], slop)
    return Or([query, suffix])


class SearchPhrasePlugin(PhrasePlugin):
    """Keep title phrases extension-independent and verify quoted identifiers."""

    class PhraseNode(PhrasePlugin.PhraseNode):
        def query(self, parser):
            fieldname = self.fieldname or parser.fieldname
            text = self.text or ""
            node = self
            if parser.search_v2 and fieldname == "title":
                title = indexed_title(text)
                if title and title != text:
                    node = copy(self)
                    node.text = text = title
            query = PhrasePlugin.PhraseNode.query(node, parser)
            if (not parser.exact_long_numbers or fieldname not in RECALL_FIELDS
                    or query is None or query is NullQuery
                    or not any(is_long_number(chunk) for chunk in text.split())):
                return query
            words = [token.text for token in parser.schema[fieldname].analyzer(text)]
            if not words:
                return Term(fieldname, "\x00")  # Keep a required but unindexable number required.
            max_gap = self.slop - 1
            if not parser.search_v2:
                query = with_legacy_pdf_suffix(query, fieldname, words, self.slop)
                # The v1 analyzer omits stop words and one-letter tokens.
                max_gap *= 2
            return ExactValueQuery(query, text, fieldname, max_gap, parser.search_v2)

    class PhraseTagger(PhrasePlugin.PhraseTagger):
        def create(self, parser, match):
            node = PhrasePlugin.PhraseTagger.create(self, parser, match)
            return SearchPhrasePlugin.PhraseNode(node.text, node.textstartchar, node.slop)

    def taggers(self, parser):
        return [(self.PhraseTagger(self.expr), 0)]


class PhraseMultitokenQueryParser(QueryParser):
    """
    The v1 tokenizer splits `123,45` into `123` and `45`. The default parser
    would join them with AND and match any document that contains both numbers
    anywhere. For values with digits (amounts, invoice numbers) a phrase requires
    the parts side by side instead. Words such as `alpha-beta` keep the default.

    With `exact_long_numbers`, every long number in the query (plain or quoted,
    inside groups, fields, boosts and boolean operators) matches only exactly.
    Wildcards are left as they are. (Fuzzy syntax is not enabled in this parser,
    so `4711815~` is the plain, exact number.)
    """

    def __init__(self, *args, search_v2, exact_long_numbers=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.search_v2 = search_v2
        self.exact_long_numbers = exact_long_numbers
        if search_v2 or exact_long_numbers:
            self.remove_plugin_class(PhrasePlugin)
            self.add_plugin(SearchPhrasePlugin())

    def term_query(self, fieldname, text, termclass, boost=1.0, tokenize=True, removestops=True):
        if self.search_v2 and fieldname == "title" and termclass is Term:
            text = indexed_title(text) or text
        # Decide before tokenization: v1 may have dropped the digit
        # (`alpha-1-beta` becomes `alpha`, `beta`).
        self._raw_term_has_digit = bool(VALUE_DIGIT_PATTERN.search(text))
        query = super().term_query(fieldname, text, termclass, boost, tokenize, removestops)
        if self.search_v2 and fieldname == "years" and termclass is Term and re.fullmatch(r"[0-9]{4}", text):
            return ConstantScoreQuery(query, score=0.0)
        if self.exact_long_numbers and termclass is Term and fieldname in RECALL_FIELDS and is_long_number(text):
            if query is None or query is NullQuery:
                return Term(fieldname, "\x00")
            if not self.search_v2:
                words = [token.text for token in self.schema[fieldname].analyzer(text)]
                query = with_legacy_pdf_suffix(query, fieldname, words)
            query = ExactValueQuery(query, text, fieldname, search_v2=self.search_v2)
        return query

    def multitoken_query(self, spec, texts, fieldname, termclass, boost):
        if getattr(self, "_raw_term_has_digit", False):
            spec = "phrase"
        return super().multitoken_query(spec, texts, fieldname, termclass, boost)


FUZZY_SEARCH_TIME_LIMIT_SECONDS = 0.5


def parse_single_value_query(query_str, field_names):
    """
    Return (value, field names to check) if the query is a single value, such as
    `RE-2024-1-00123`, `"RE-2024-1-00123"`, `(RE-2024-1-00123)` or
    `content:RE-2024-1-00123`; otherwise (None, field names).
    """
    value = (query_str or "").strip()
    fields = ("content", "title")
    while True:
        if len(value) > 2 and value[0] == "(" and value[-1] == ")":
            value = value[1:-1].strip()
            continue
        prefix, separator, rest = value.partition(":")
        if separator and prefix in field_names and prefix in ("content", "title") and rest:
            fields = (prefix,)
            value = rest.strip()
            continue
        break
    if len(value) > 2 and value[0] == value[-1] == '"':
        # Inside quotes everything is literal text, parentheses included.
        value = value[1:-1]
        return (value, fields) if re.fullmatch(r'[^\s"]+', value) else (None, fields)
    if re.fullmatch(r'[^\s"*?()^~]+', value) and value.split(":", 1)[0] not in field_names:
        return value, fields
    return None, fields


def build_search_query_parser(schema, exact_long_numbers):
    # The internal recall fields have no public field syntax.
    public_schema = Schema(**{
        name: schema[name] for name in schema.names()
        if name not in (PAGE_ENDS_FIELD, FILE_HASH_FIELD, TEXT_GROUP_FIELD) and name not in RECALL_FIELDS.values()
    })
    parser = PhraseMultitokenQueryParser(
        None, public_schema, search_v2=has_search_v2(schema), exact_long_numbers=exact_long_numbers,
    )
    parser.add_plugin(MultifieldPlugin(SEARCH_FIELDS, fieldboosts=FIELD_BOOSTS))
    return parser


SEARCH_FIELDS = ("title", "content")
FIELD_BOOSTS = {"title": 2.0, "content": 1.0}
RESULT_LIMIT = 50
MAX_EXPANDED_WORDS = 6
MAX_TYPO_WORD_LENGTH = 48
MAX_TYPO_TERMS_PER_FIELD = 12
MAX_TYPO_WORDS_SCANNED_PER_FIELD = 4096
_BOOLEAN_OPERATORS = {"AND", "OR", "NOT", "ANDNOT", "ANDMAYBE", "REQUIRE"}


def textual_query(field, words, slop=1):
    boost = FIELD_BOOSTS[field]
    if len(words) == 1:
        return Term(field, words[0], boost=boost)
    return Phrase(field, words, slop=slop, boost=boost)


def expansion_inputs(query_str, schema):
    """A short implicit AND of scoped words, with optional exact year clauses.

    An isolated amount can also be quoted or field-scoped. The full parser owns
    everything else, including Boolean and positional expressions.
    """
    single_value, fields = parse_single_value_query(query_str, schema.names())
    if single_value and is_amount(single_value):
        return [(single_value, fields)], []
    words = []
    filters = []
    for chunk in query_str.split():
        prefix, separator, word = chunk.partition(":")
        fields = SEARCH_FIELDS
        if separator:
            if prefix == "years" and re.fullmatch(r"[0-9]{4}", word):
                filters.append(ConstantScoreQuery(Term("years", word), score=0.0))
                continue
            if prefix not in SEARCH_FIELDS:
                return [], []
            fields = (prefix,)
        else:
            word = prefix
        if len(word) > MAX_TYPO_WORD_LENGTH:
            return [], []
        # Keep a required number literal even when another word expands.
        # Only alphabetic hyphenations share the parser's implicit AND.
        if word.isdecimal():
            words.append((word, fields))
            continue
        parts = word.split("-")
        if any(not part.isalpha() or part in _BOOLEAN_OPERATORS for part in parts):
            return [], []
        words.extend((part.lower(), fields) for part in parts)
    if len(words) + len(filters) > MAX_EXPANDED_WORDS:
        return [], []
    return words, filters


def matching_terms(searcher, field, words):
    return [textual_query(field, [word]) for word in words if searcher.doc_frequency(field, word)]


def indexed_value_queries(searcher, value, fields):
    queries = []
    for field in fields:
        words = [token.text for token in searcher.schema[field].analyzer(value)]
        if words and all(searcher.doc_frequency(field, word) for word in words):
            queries.append(textual_query(field, words))
    return queries


def equivalent_amount(value):
    """Switch decimal notation when grouping is absent or unambiguous."""
    value = value.strip().strip("€$£").strip()
    integer, decimal, cents = value[:-3], value[-3], value[-2:]
    opposite = "," if decimal == "." else "."
    if decimal not in integer:
        return integer.replace(opposite, decimal) + opposite + cents
    return None


def near_amounts(value):
    """One changed digit in the cents or units, preserving digit widths."""
    value = value.strip().strip("€$£").strip()
    notations = (value, equivalent_amount(value))
    for notation in filter(None, notations):
        for offset in range(len(notation) - 4, len(notation)):
            old = notation[offset]
            if old.isdecimal():
                for digit in "0123456789":
                    if digit != old:
                        yield notation[:offset] + digit + notation[offset + 1:]


def spelling_queries(searcher, field, word):
    spelling = german_spelling(word)
    yield from matching_terms(searcher, field, (spelling,) if spelling != word else ())
    recall_field = RECALL_FIELDS[field]
    # The unchanged spelling retrieves a literal German compound component.
    # The folded spelling retrieves an accented spelling of the same word.
    if searcher.doc_frequency(recall_field, spelling):
        yield Term(recall_field, spelling, boost=FIELD_BOOSTS[field])


def typo_queries(searcher, field, word, deadline):
    edits = 0 if len(word) <= 3 else 1 if len(word) <= 7 else 2
    if not edits:
        return []
    # Whoosh's default terms_within scans the whole prefix range. Bound the
    # number of terms visited as well as the number of postings we open.
    prefix = word[:1] if len(word) == 4 else word[:2]
    candidates = []
    letters = set(word)
    reader = searcher.reader()
    for encoded in islice(reader.expand_prefix(field, prefix), MAX_TYPO_WORDS_SCANNED_PER_FIELD):
        if time.monotonic() >= deadline:
            break
        candidate = searcher.schema[field].from_bytes(encoded)
        if candidate == word or not candidate.isalpha() or abs(len(candidate) - len(word)) > edits:
            continue
        # One edit can introduce at most one missing letter. This cheap
        # lower bound avoids most distance matrices in a crowded prefix.
        if len(letters.difference(candidate)) > edits:
            continue
        difference = distance(word, candidate, limit=edits)
        if difference <= edits:
            candidates.append((difference, -searcher.doc_frequency(field, candidate), candidate))
    return [
        Term(field, candidate, boost=FIELD_BOOSTS[field] / difference)
        for difference, _, candidate in sorted(candidates)[:MAX_TYPO_TERMS_PER_FIELD]
    ]


class StreamingOr(Or):
    # Keep fuzzy collection interruptible between hits on small indexes too.
    matcher_type = Or.DEFAULT_MATCHER


def expansion_query(filters, literal_and_recall, alternatives):
    # At least one word must use the current tier and every word must match.
    # This avoids re-ranking all the exact hits on each pass.
    if not any(alternatives) or not all(literal_and_recall):
        return NullQuery
    expanded = StreamingOr([query for group in alternatives for query in group])
    if len(alternatives) == 1:
        return And([expanded, *filters]).normalize()
    return And([*(StreamingOr(queries) for queries in literal_and_recall), *filters, expanded]).normalize()


class DeadlineCollector(WrappingCollector):
    """Check time while Whoosh collapses matches into groups."""

    def __init__(self, child, deadline):
        super().__init__(child)
        self.deadline = deadline

    def matches(self):
        for docnum in self.child.matches():
            if time.monotonic() >= self.deadline:
                raise TimeLimit
            yield docnum


def search_documents(searcher, query_str, *, group_versions=False):
    """Yield ranked hits without reading stored text for ordinary candidates."""
    search_v2 = has_search_v2(searcher.schema)
    if search_v2:
        query_str = join_search_lines(normalize_search_text(query_str), set())
    long_number = query_has_long_number(query_str)
    parser = build_search_query_parser(searcher.schema, exact_long_numbers=long_number)
    collapse = TEXT_GROUP_FIELD if group_versions and TEXT_GROUP_FIELD in searcher.schema else None
    exclusions = []

    def exclude_earlier_groups(query):
        return AndNot(query, Or(list(exclusions))) if exclusions else query

    seen = set()

    def record(hits):
        for hit in hits:
            if hit.docnum in seen:
                continue
            seen.add(hit.docnum)
            if collapse:
                group = hit.get(collapse)
                exclusions.append(Term(collapse, group) if group else Term("id", hit["id"]))
            yield hit

    yield from record(searcher.search(parser.parse(query_str), limit=RESULT_LIMIT, collapse=collapse))
    if len(seen) == RESULT_LIMIT or long_number:
        return

    words, filters = expansion_inputs(query_str, searcher.schema)
    if not words:
        return

    literal = []
    recall = []
    for word, fields in words:
        literal.append(indexed_value_queries(searcher, word, fields))
        if is_amount(word):
            equivalent = equivalent_amount(word)
            recall.append(indexed_value_queries(searcher, equivalent, fields) if equivalent else [])
        elif search_v2 and word.isalpha():
            recall.append([query for field in fields for query in spelling_queries(searcher, field, word)])
        else:
            recall.append([])

    combined = [main + alt for main, alt in zip(literal, recall)]
    normalized = expansion_query(filters, combined, recall)
    if normalized is not NullQuery:
        yield from record(searcher.search(
            exclude_earlier_groups(normalized), mask=None if collapse else set(seen),
            limit=RESULT_LIMIT - len(seen), collapse=collapse,
        ))
    if len(seen) >= RESULT_LIMIT:
        return

    deadline = time.monotonic() + FUZZY_SEARCH_TIME_LIMIT_SECONDS
    variants = []
    for word, fields in words:
        if is_amount(word):
            variants.append([
                query for value in near_amounts(word)
                for query in indexed_value_queries(searcher, value, fields)
            ])
        elif word.isdecimal():
            variants.append([])
        else:
            variants.append([query for field in fields for query in typo_queries(searcher, field, word, deadline)])
    typo_query = expansion_query(filters, [main + alt for main, alt in zip(combined, variants)], variants)
    if typo_query is NullQuery:
        return

    if collapse:
        # Whoosh's time-limit wrapper collects directly and would bypass
        # collapsing. Check the deadline in the collector's match iterator.
        collector = CollapseCollector(
            DeadlineCollector(searcher.collector(limit=RESULT_LIMIT - len(seen)), deadline), collapse,
        )
    else:
        # Allow one slot per earlier hit and skip those when yielding results.
        collector = TimeLimitCollector(
            searcher.collector(limit=RESULT_LIMIT),
            timelimit=max(0.0, deadline - time.monotonic()),
            use_alarm=False,
        )
    try:
        searcher.search_with_collector(exclude_earlier_groups(typo_query), collector)
    except TimeLimit:
        collector.finish()
        logger.info("Typo search stopped after the time limit.")
    for hit in record(collector.results()):
        yield hit
        if len(seen) == RESULT_LIMIT:
            return
