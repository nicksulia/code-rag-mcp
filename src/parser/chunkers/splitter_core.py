"""Recursive text splitter core and line-span utilities."""

from .languages import (
    DEFAULT_SEPARATORS,
    LANGCHAIN_SEPARATORS,
    SectionSpan,
    SymbolHint,
)


class RecursiveCharacterTextSplitterCore:
    """Core recursive character splitter over language separator hierarchies."""

    def __init__(
        self,
        chunk_size: int = 800,
        chunk_overlap: int = 100,
        separators: list[str] | None = None,
        keep_separator: bool = True,
    ) -> None:
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.separators = separators or DEFAULT_SEPARATORS
        self.keep_separator = keep_separator

    def split_text(self, text: str) -> list[str]:
        """Split text recursively using configured separators."""
        return self._split_text(text, self.separators)

    def _select_separator(
        self, text: str, separators: list[str]
    ) -> tuple[str, list[str]]:
        for idx, sep in enumerate(separators):
            if sep == "":
                return sep, []
            if sep in text:
                return sep, separators[idx + 1 :]
        return separators[-1], []

    def _split_text(self, text: str, separators: list[str]) -> list[str]:
        separator, new_separators = self._select_separator(text, separators)
        splits = self._split_on_separator(text, separator)
        final_chunks: list[str] = []
        good_splits: list[str] = []
        joiner = "" if self.keep_separator else separator

        for part in splits:
            if len(part) < self.chunk_size:
                good_splits.append(part)
                continue
            if good_splits:
                final_chunks.extend(self._merge_splits(good_splits, joiner))
                good_splits = []
            if new_separators:
                final_chunks.extend(self._split_text(part, new_separators))
            else:
                final_chunks.append(part)

        if good_splits:
            final_chunks.extend(self._merge_splits(good_splits, joiner))
        return final_chunks

    def _split_on_separator(self, text: str, separator: str) -> list[str]:
        if not separator:
            return list(text)
        if not self.keep_separator:
            return [part for part in text.split(separator) if part]
        parts = text.split(separator)
        result = [parts[0]] if parts[0] else []
        result.extend(separator + part for part in parts[1:])
        return result

    def _trim_overlap_window(
        self,
        current_doc: list[str],
        total: int,
        next_len: int,
        separator: str,
    ) -> tuple[list[str], int]:
        sep_len = len(separator)
        while current_doc and (
            total > self.chunk_overlap
            or (total > 0 and total + next_len + sep_len > self.chunk_size)
        ):
            total -= len(current_doc[0]) + (sep_len if len(current_doc) > 1 else 0)
            current_doc = current_doc[1:]
        return current_doc, total

    def _merge_splits(self, splits: list[str], separator: str) -> list[str]:
        docs: list[str] = []
        current_doc: list[str] = []
        total = 0
        sep_len = len(separator)

        for part in splits:
            part_len = len(part)
            extra = sep_len if current_doc else 0
            if total + part_len + extra > self.chunk_size and total > 0:
                doc = separator.join(current_doc).strip()
                if doc:
                    docs.append(doc)
                current_doc, total = self._trim_overlap_window(
                    current_doc, total, part_len, separator
                )
            current_doc.append(part)
            total += part_len + (sep_len if len(current_doc) > 1 else 0)

        doc = separator.join(current_doc).strip()
        if doc:
            docs.append(doc)
        return docs


def _find_sub_offset(text: str, sub: str, clean_sub: str, cursor: int) -> int:
    pos = text.find(sub, cursor)
    if pos == -1:
        pos = text.find(clean_sub, cursor)
    return cursor if pos == -1 else pos


def subdivide_with_recursive_splitter(
    span: tuple[int, int, str],
    language: str,
    chunk_size: int,
    chunk_overlap: int,
    hint: SymbolHint = None,
) -> list[SectionSpan]:
    """Subdivide an oversized section span while preserving 1-indexed line bounds."""
    start_line, end_line, text = span
    if len(text) <= chunk_size:
        return [(start_line, end_line, text, hint)]

    separators = LANGCHAIN_SEPARATORS.get(language, DEFAULT_SEPARATORS)
    splitter = RecursiveCharacterTextSplitterCore(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=separators,
        keep_separator=True,
    )
    sub_splits = splitter.split_text(text)
    if not sub_splits:
        return [(start_line, end_line, text, hint)]

    results: list[SectionSpan] = []
    cursor = 0
    for sub in sub_splits:
        clean_sub = sub.strip()
        if not clean_sub:
            continue
        pos = _find_sub_offset(text, sub, clean_sub, cursor)
        cursor = max(cursor, pos + 1)
        sub_start = start_line + text[:pos].count("\n")
        sub_end = min(end_line, max(sub_start, sub_start + clean_sub.count("\n")))
        results.append((sub_start, sub_end, clean_sub, hint))

    return results or [(start_line, end_line, text, hint)]


def trim_span_lines(
    lines: list[str], start_idx: int, end_idx: int
) -> tuple[int, int, str] | None:
    """Trim leading and trailing blank lines from 0-indexed inclusive bounds."""
    start = start_idx
    end = end_idx
    while start <= end and not lines[start].strip():
        start += 1
    while end >= start and not lines[end].strip():
        end -= 1
    if start > end:
        return None
    return start + 1, end + 1, "\n".join(lines[start : end + 1])


def split_line_range(
    lines: list[str], start_line: int, end_line: int, max_size: int
) -> list[tuple[int, int]]:
    """Split a 1-indexed line range into contiguous spans fitting inside `max_size`."""
    if start_line > end_line:
        return []
    ranges: list[tuple[int, int]] = []
    cur_start, cur_len = start_line, 0
    for ln in range(start_line, end_line + 1):
        line_len = len(lines[ln - 1])
        added = line_len + (1 if ln > cur_start else 0)
        if cur_len > 0 and cur_len + added > max_size:
            ranges.append((cur_start, ln - 1))
            cur_start, cur_len = ln, line_len
        else:
            cur_len += added
    ranges.append((cur_start, end_line))
    return ranges


def reserve_unique_span(
    start_line: int,
    end_line: int,
    used_spans: set[tuple[int, int]],
    reserved_spans: set[tuple[int, int]] | None = None,
) -> tuple[int, int]:
    """Adjust and record `(start_line, end_line)` so chunk spans never collide."""
    blocked = used_spans | (reserved_spans or set())
    start, end = start_line, max(start_line, end_line)
    while (start, end) in blocked:
        if start > 1:
            start -= 1
        else:
            end += 1
    used_spans.add((start, end))
    return start, end


__all__ = [
    "RecursiveCharacterTextSplitterCore",
    "reserve_unique_span",
    "split_line_range",
    "subdivide_with_recursive_splitter",
    "trim_span_lines",
]
