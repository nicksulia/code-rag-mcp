"""
SQLite FTS5 lexical ranking engine for multi-repository codebases.
Distinguishes between symbol names, signatures, repository/file paths, docstrings, and code body with field-weighted native BM25 scoring.
"""

import contextlib
from pathlib import Path
import re
import sqlite3
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from ..models.schema import CodeChunk


FIELD_WEIGHTS = {
    "symbol": 4.5,
    "signature": 2.5,
    "path": 3.0,
    "docstring": 2.0,
    "body": 1.0,
}

FIELD_B_PARAMS = {
    "symbol": 0.5,
    "signature": 0.6,
    "docstring": 0.75,
    "path": 0.5,
    "body": 0.85,
}

_SUBWORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_QUOTED_PHRASE_RE = re.compile(r'"([^"]*)"')
_SQL_IN_BATCH = 500


def _chunked(items: Sequence, size: int) -> Iterable[Sequence]:
    """Yield slices of *items* with at most *size* elements."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _normalize_path_text(repo_id: str, file_path: str) -> str:
    """Normalize repository and file path separators to whitespace for tokenization."""
    return (
        f"{repo_id} {file_path}".replace("/", " ")
        .replace("\\", " ")
        .replace("-", " ")
        .replace(".", " ")
    )


def _iter_query_segments(query: str) -> Iterable[Tuple[str, bool]]:
    """Yield (segment_text, is_quoted_phrase) slices in source order."""
    pos = 0
    for match in _QUOTED_PHRASE_RE.finditer(query):
        if match.start() > pos:
            yield query[pos : match.start()], False
        yield match.group(1), True
        pos = match.end()
    if pos < len(query):
        yield query[pos:], False


class BM25LexicalStore:
    """SQLite FTS5-backed lexical store supporting field weights and phrase queries."""

    def __init__(self, data_dir: str = "./data", k1: float = 1.2):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "bm25f_v2.db"
        self.k1 = k1
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        """Opens a SQLite connection configured with busy_timeout=30000ms."""
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    def _init_db(self):
        with contextlib.closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            cursor = conn.cursor()
            # Drop legacy custom BM25F tables cleanly when initializing FTS5 schema
            cursor.execute("DROP TABLE IF EXISTS bm25f_index")
            cursor.execute("DROP TABLE IF EXISTS chunk_field_lengths")

            cursor.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    symbol_tokens,
                    signature_tokens,
                    path_tokens,
                    docstring_tokens,
                    body_tokens,
                    repo_id UNINDEXED,
                    chunk_id UNINDEXED,
                    tokenize = "unicode61 tokenchars '_'"
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS fts_chunk_map (
                    chunk_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    fts_rowid INTEGER NOT NULL
                )
                """
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_fts_chunk_map_repo ON fts_chunk_map(repo_id)"
            )
            conn.commit()

    def tokenize_code(self, text: Optional[str]) -> List[str]:
        if not text:
            return []
        words = re.findall(r"[A-Za-z0-9_]+", text)
        tokens: List[str] = []
        for w in words:
            tokens.append(w.lower())
            # Split camelCase/PascalCase/acronym/digit boundaries BEFORE lowercasing
            subparts = _SUBWORD_RE.findall(w)
            if len(subparts) > 1:
                tokens.extend(s.lower() for s in subparts)
        return tokens

    def _delete_fts_rowids(self, cursor: sqlite3.Cursor, rowids: Sequence[int]) -> None:
        """Delete rows from chunks_fts in bounded SQLite IN-clause batches."""
        for batch in _chunked(rowids, _SQL_IN_BATCH):
            placeholders = ",".join("?" for _ in batch)
            cursor.execute(
                f"DELETE FROM chunks_fts WHERE rowid IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders only
                batch,
            )

    def _delete_chunk_ids(
        self, cursor: sqlite3.Cursor, chunk_ids: Sequence[str]
    ) -> None:
        """Remove existing chunks from both chunks_fts and fts_chunk_map by chunk_id."""
        unique_ids = list(dict.fromkeys(chunk_ids))
        for batch in _chunked(unique_ids, _SQL_IN_BATCH):
            placeholders = ",".join("?" for _ in batch)
            cursor.execute(
                f"SELECT fts_rowid FROM fts_chunk_map WHERE chunk_id IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders only
                batch,
            )
            rowids = [row[0] for row in cursor.fetchall()]
            if rowids:
                self._delete_fts_rowids(cursor, rowids)
            cursor.execute(
                f"DELETE FROM fts_chunk_map WHERE chunk_id IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders only
                batch,
            )

    def add_chunks(self, chunks: List[CodeChunk]):
        if not chunks:
            return
        unique_chunks = list({chunk.chunk_id: chunk for chunk in chunks}.values())

        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            self._delete_chunk_ids(cursor, [c.chunk_id for c in unique_chunks])

            for chunk in unique_chunks:
                sym_tokens = " ".join(self.tokenize_code(chunk.symbol_name))
                sig_tokens = " ".join(
                    self.tokenize_code("\n".join(chunk.raw_content.splitlines()[:3]))
                )
                path_tokens = " ".join(
                    self.tokenize_code(
                        _normalize_path_text(chunk.repo_id, chunk.file_path)
                    )
                )
                doc_tokens = " ".join(self.tokenize_code(chunk.docstring))
                body_tokens = " ".join(self.tokenize_code(chunk.raw_content))

                cursor.execute(
                    """
                    INSERT INTO chunks_fts (
                        symbol_tokens,
                        signature_tokens,
                        path_tokens,
                        docstring_tokens,
                        body_tokens,
                        repo_id,
                        chunk_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sym_tokens,
                        sig_tokens,
                        path_tokens,
                        doc_tokens,
                        body_tokens,
                        chunk.repo_id,
                        chunk.chunk_id,
                    ),
                )
                fts_rowid = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO fts_chunk_map (chunk_id, repo_id, fts_rowid) VALUES (?, ?, ?)",
                    (chunk.chunk_id, chunk.repo_id, fts_rowid),
                )

            conn.commit()

    def delete_repo_chunks(self, repo_id: str):
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT fts_rowid FROM fts_chunk_map WHERE repo_id = ?",
                (repo_id,),
            )
            rowids = [row[0] for row in cursor.fetchall()]
            if rowids:
                self._delete_fts_rowids(cursor, rowids)
            cursor.execute(
                "DELETE FROM fts_chunk_map WHERE repo_id = ?",
                (repo_id,),
            )
            conn.commit()

    def delete_file_chunks(self, repo_id: str, chunk_ids: List[str]):
        if not chunk_ids:
            return
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            self._delete_chunk_ids(cursor, chunk_ids)
            conn.commit()

    def _build_fts_query(self, query: str) -> Tuple[str, List[str]]:
        """Build a safe FTS5 MATCH expression preserving quoted phrases and sanitizing operators."""
        clauses: Dict[str, None] = {}
        query_tokens: Dict[str, None] = {}

        for segment, is_phrase in _iter_query_segments(query):
            tokens = self.tokenize_code(segment)
            if not tokens:
                continue
            query_tokens.update(dict.fromkeys(tokens))
            if is_phrase:
                clauses['"' + " ".join(tokens) + '"'] = None
            else:
                clauses.update(dict.fromkeys(f'"{tok}"' for tok in tokens))

        if not clauses:
            return "", []
        return " OR ".join(clauses), list(query_tokens)

    def search_bm25(
        self,
        query: str,
        repo_ids: Optional[List[str]] = None,
        limit: int = 15,
        field_weights: Optional[Dict[str, float]] = None,
    ) -> List[Tuple[str, float, List[str]]]:
        """
        Executes FTS5 BM25 ranking with configurable per-field weights.
        Returns: List of (chunk_id, score, matched_tokens).
        """
        if not query or limit <= 0:
            return []

        fts_query, query_tokens = self._build_fts_query(query)
        if not fts_query:
            return []

        weights = dict(FIELD_WEIGHTS)
        if field_weights:
            weights.update(field_weights)

        sql = (
            "SELECT chunk_id, bm25(chunks_fts, ?, ?, ?, ?, ?) AS score, "
            "symbol_tokens, signature_tokens, path_tokens, docstring_tokens, body_tokens "
            "FROM chunks_fts WHERE chunks_fts MATCH ?"
        )
        params: List[object] = [
            float(weights["symbol"]),
            float(weights["signature"]),
            float(weights["path"]),
            float(weights["docstring"]),
            float(weights["body"]),
            fts_query,
        ]
        if repo_ids:
            placeholders = ",".join("?" for _ in repo_ids)
            sql += f" AND repo_id IN ({placeholders})"
            params.extend(repo_ids)
        sql += " ORDER BY score ASC LIMIT ?"
        params.append(int(limit))

        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows = cursor.fetchall()

        results: List[Tuple[str, float, List[str]]] = []
        for chunk_id, raw_score, sym_s, sig_s, path_s, doc_s, body_s in rows:
            doc_tokens = set()
            for col in (sym_s, sig_s, path_s, doc_s, body_s):
                if col:
                    doc_tokens.update(col.split())
            matched_terms = [tok for tok in query_tokens if tok in doc_tokens]
            results.append((chunk_id, max(0.0, -float(raw_score)), matched_terms))
        return results
