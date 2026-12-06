"""
Multi-Vector dense storage and similarity search engine.
Indexes dual vectors per code chunk: Signature/Intent Vector (V_sig) and Implementation Vector (V_body),
stored separately from chunk metadata as L2-normalized IEEE 754 float16 and 1-bit sign blobs.
"""

import contextlib
import inspect
import json
import math
import sqlite3
import struct
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..models.schema import ChunkType, CodeChunk
from ._vector_search import (
    DualQuery,
    F16RescoreOps,
    encode_dual_query,
    hydrate_chunks_by_id,
    prepare_v2_migration_batch,
    rescore_f16_candidates,
    shortlist_hamming_candidates,
)
from .embeddings import BaseEmbeddingEngine, EmbeddingFactory

try:
    import numpy as _np
except ImportError:
    _np = None

_F16_MAX = 65504.0
_SQL_IN_BATCH = 500
_META_COLUMNS = (
    "chunk_id, repo_id, file_path, language, start_line, end_line, "
    "raw_content, enriched_content, symbol_name, chunk_type, "
    "parent_symbol, imports_json, docstring"
)


def cosine_similarity(v1: Sequence[float], v2: Sequence[float]) -> float:
    """Compute clamped dot product / cosine similarity for equal-length vectors."""
    if not v1 or not v2 or len(v1) != len(v2):
        return 0.0
    return max(0.0, min(1.0, math.sumprod(v1, v2)))


def _l2_normalize(vec: Sequence[float]) -> Tuple[float, ...]:
    """Return an L2 unit-normalized tuple for *vec* (zero-safe)."""
    if not vec:
        return ()
    norm_sq = math.sumprod(vec, vec)
    if norm_sq <= 0.0:
        return (0.0,) * len(vec)
    norm = math.sqrt(norm_sq)
    return tuple(float(v) / norm for v in vec)


def pack_f16(vec: Sequence[float]) -> bytes:
    """L2-normalize *vec*, clamp to IEEE 754 binary16 range, and pack little-endian float16."""
    if not vec:
        return b""
    normed = _l2_normalize(vec)
    clamped = tuple(max(-_F16_MAX, min(_F16_MAX, v)) for v in normed)
    return struct.pack(f"<{len(clamped)}e", *clamped)


def unpack_f16(blob: bytes) -> Tuple[float, ...]:
    """Unpack little-endian IEEE 754 float16 bytes into a tuple of floats."""
    if not blob:
        return ()
    return struct.unpack(f"<{len(blob) // 2}e", blob)


def pack_sign_bits(vec: Sequence[float]) -> bytes:
    """Pack 1-bit sign indicators (1 for components >= 0.0) in little-endian bit order."""
    dim = len(vec)
    if dim == 0:
        return b""
    buf = bytearray((dim + 7) // 8)
    for idx, val in enumerate(vec):
        if val >= 0.0:
            buf[idx >> 3] |= 1 << (idx & 7)
    return bytes(buf)


def bits_to_int(blob: bytes) -> int:
    """Convert little-endian packed sign bytes to an integer for XOR + bit_count()."""
    if not blob:
        return 0
    return int.from_bytes(blob, "little")


def _chunked(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    """Yield slices of *items* up to *size* elements."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _has_real_method(engine: Any, name: str) -> bool:
    """Return True only when *name* is defined on *engine*'s class or instance dict."""
    return callable(getattr(type(engine), name, None)) or name in getattr(
        engine, "__dict__", {}
    )


def _supports_strict(fn: Any) -> bool:
    """Return True if *fn* (or its wrapped mock target) accepts an explicit ``strict`` parameter."""
    wraps = getattr(fn, "_mock_wraps", None)
    side_effect = getattr(fn, "side_effect", None)
    target = (
        wraps if wraps is not None else (side_effect if callable(side_effect) else fn)
    )
    try:
        params = inspect.signature(target).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "strict" for p in params)


def _chunk_to_meta_row(chunk: CodeChunk) -> Tuple[Any, ...]:
    """Serialize a CodeChunk into a 13-column chunks_meta row tuple."""
    chunk_type_val = (
        chunk.chunk_type.value
        if isinstance(chunk.chunk_type, ChunkType)
        else chunk.chunk_type
    )
    return (
        chunk.chunk_id,
        chunk.repo_id,
        chunk.file_path,
        chunk.language,
        chunk.start_line,
        chunk.end_line,
        chunk.raw_content,
        chunk.enriched_content,
        chunk.symbol_name,
        chunk_type_val,
        chunk.parent_symbol,
        json.dumps(chunk.imports),
        chunk.docstring,
    )


def _pack_vector_row(
    chunk_id: str,
    repo_id: str,
    sig_vec: Sequence[float],
    body_vec: Sequence[float],
) -> Tuple[str, str, int, bytes, bytes, bytes, bytes]:
    """Quantize dual float vectors into a chunk_vectors row tuple."""
    dim = len(sig_vec) if sig_vec else len(body_vec)
    return (
        chunk_id,
        repo_id,
        dim,
        pack_f16(sig_vec),
        pack_f16(body_vec),
        pack_sign_bits(sig_vec),
        pack_sign_bits(body_vec),
    )


def _upsert_meta_rows(
    cursor: sqlite3.Cursor, meta_rows: Sequence[Tuple[Any, ...]]
) -> None:
    cursor.executemany(
        f"INSERT OR REPLACE INTO chunks_meta ({_META_COLUMNS}) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        meta_rows,
    )


def _upsert_vector_rows(
    cursor: sqlite3.Cursor, vector_rows: Sequence[Tuple[Any, ...]]
) -> None:
    cursor.executemany(
        "INSERT OR REPLACE INTO chunk_vectors "
        "(chunk_id, repo_id, dim, sig_f16, body_f16, sig_bits, body_bits) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        vector_rows,
    )


def _row_to_chunk(row: Tuple[Any, ...]) -> CodeChunk:
    """Hydrate a CodeChunk from an explicit 13-column chunks_meta row."""
    return CodeChunk(
        chunk_id=row[0],
        repo_id=row[1],
        file_path=row[2],
        language=row[3],
        start_line=row[4],
        end_line=row[5],
        raw_content=row[6],
        enriched_content=row[7],
        symbol_name=row[8],
        chunk_type=ChunkType(row[9]),
        parent_symbol=row[10],
        imports=json.loads(row[11]) if row[11] else [],
        docstring=row[12],
    )


class VectorStore:
    def __init__(
        self,
        data_dir: str = "./data",
        embedding_engine: Optional[BaseEmbeddingEngine] = None,
        dimension_provider: Optional[Callable[[], Optional[int]]] = None,
    ):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "vectors_v2.db"
        self.embedding_engine = embedding_engine or EmbeddingFactory.create(dim=384)
        # Lazy: never read engine.dimension at construction time, that would
        # pull the embedding model into memory at startup.
        self._dimension_provider = dimension_provider
        self._cache_lock = threading.RLock()
        self._hamming_entries: Optional[List[Tuple[str, str, int, int, int]]] = None
        self._cache_data_version: Optional[int] = None
        self._cache_conn: Optional[sqlite3.Connection] = None
        self._init_db()

    @property
    def dimension(self) -> Optional[int]:
        """Resolved lazily from the provider, else from the engine on demand."""
        if self._dimension_provider is not None:
            try:
                dim = self._dimension_provider()
            except Exception:
                dim = None
            if dim:
                return int(dim)
        return self.embedding_engine.dimension

    def _connect(
        self,
        *,
        check_same_thread: bool = True,
        isolation_level: Optional[str] = "",
    ) -> sqlite3.Connection:
        """Open a SQLite connection configured with busy_timeout=30000ms."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=check_same_thread,
            isolation_level=isolation_level,
        )
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    def _init_db(self):
        has_legacy = False
        with contextlib.closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS chunks_meta (
                    chunk_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    language TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    raw_content TEXT NOT NULL,
                    enriched_content TEXT NOT NULL,
                    symbol_name TEXT,
                    chunk_type TEXT NOT NULL,
                    parent_symbol TEXT,
                    imports_json TEXT,
                    docstring TEXT
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunks_meta_repo ON chunks_meta(repo_id)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunks_meta_file ON chunks_meta(repo_id, file_path)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunks_meta_symbol ON chunks_meta(symbol_name)"
            )
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS chunk_vectors (
                    chunk_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    sig_f16 BLOB NOT NULL,
                    body_f16 BLOB NOT NULL,
                    sig_bits BLOB NOT NULL,
                    body_bits BLOB NOT NULL
                )
            """)
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunk_vectors_repo ON chunk_vectors(repo_id)"
            )
            cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_v2'"
            )
            has_legacy = cursor.fetchone() is not None
            conn.commit()

        if has_legacy:
            self.migrate_from_v2()

    def migrate_from_v2(self, batch_size: int = 500) -> int:
        """
        Stream legacy chunks_v2 rows in batches into chunks_meta + chunk_vectors,
        drop chunks_v2 once all rows commit, and VACUUM when rows were migrated.
        """
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")

        migrated_rows = 0
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_v2'"
            )
            if cursor.fetchone() is None:
                return 0

            last_rowid = 0
            while True:
                cursor.execute(
                    """
                    SELECT
                        rowid, chunk_id, repo_id, file_path, language,
                        start_line, end_line, raw_content, enriched_content,
                        symbol_name, chunk_type, parent_symbol,
                        imports_json, docstring, sig_embedding_json, body_embedding_json
                    FROM chunks_v2
                    WHERE rowid > ?
                    ORDER BY rowid ASC
                    LIMIT ?
                    """,
                    (last_rowid, batch_size),
                )
                rows = cursor.fetchall()
                if not rows:
                    break

                last_rowid, meta_batch, vec_batch = prepare_v2_migration_batch(
                    rows, _pack_vector_row
                )
                _upsert_meta_rows(cursor, meta_batch)
                _upsert_vector_rows(cursor, vec_batch)
                conn.commit()
                migrated_rows += len(rows)

            cursor.execute("DROP TABLE chunks_v2")
            conn.commit()
            if migrated_rows > 0:
                conn.execute("VACUUM")

        self._invalidate_cache()
        return migrated_rows

    def _ensure_cache_conn(self) -> sqlite3.Connection:
        if self._cache_conn is None:
            self._cache_conn = self._connect(
                check_same_thread=False, isolation_level=None
            )
        return self._cache_conn

    def _invalidate_cache(self) -> None:
        with self._cache_lock:
            self._hamming_entries = None
            self._cache_data_version = None

    def _get_hamming_entries(self) -> List[Tuple[str, str, int, int, int]]:
        with self._cache_lock:
            conn = self._ensure_cache_conn()
            dv = conn.execute("PRAGMA data_version").fetchone()[0]
            if self._hamming_entries is None or self._cache_data_version != dv:
                rows = conn.execute(
                    "SELECT chunk_id, repo_id, dim, sig_bits, body_bits FROM chunk_vectors"
                ).fetchall()
                self._hamming_entries = [
                    (
                        chunk_id,
                        repo_id,
                        int(dim),
                        bits_to_int(sig_bits),
                        bits_to_int(body_bits),
                    )
                    for chunk_id, repo_id, dim, sig_bits, body_bits in rows
                ]
                self._cache_data_version = dv
            return self._hamming_entries

    def close(self) -> None:
        """Close the lazy persistent cache connection if opened."""
        with self._cache_lock:
            conn = self._cache_conn
            self._cache_conn = None
            self._hamming_entries = None
            self._cache_data_version = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _extract_signature_text(self, chunk: CodeChunk) -> str:
        parts = [
            f"repo: {chunk.repo_id}",
            f"file: {chunk.file_path}",
        ]
        if chunk.symbol_name:
            parts.append(f"symbol: {chunk.symbol_name}")
        if chunk.parent_symbol:
            parts.append(f"scope: {chunk.parent_symbol}")
        parts.append(
            f"kind: {chunk.chunk_type.value if hasattr(chunk.chunk_type, 'value') else chunk.chunk_type}"
        )
        if chunk.docstring:
            parts.append(f"doc: {chunk.docstring}")
        if chunk.imports:
            parts.append(f"imports: {', '.join(chunk.imports[:3])}")

        # Add first 3 lines of raw content (usually declaration/signature)
        first_lines = "\n".join(chunk.raw_content.splitlines()[:3])
        parts.append(first_lines)
        return "\n".join(parts)

    def _extract_body_text(self, chunk: CodeChunk) -> str:
        header = f"repo: {chunk.repo_id} | file: {chunk.file_path}"
        enriched = chunk.enriched_content or ""
        raw = chunk.raw_content or ""
        if enriched and enriched != raw and enriched.endswith(raw):
            prefix = enriched[: len(enriched) - len(raw)].rstrip()
            if prefix:
                return f"{header}\n{prefix}\n{raw}"
        return f"{header}\n{raw}"

    def _fallback_dimension(self) -> Optional[int]:
        fallback = getattr(self.embedding_engine, "_fallback", None)
        if fallback is None:
            return None
        dim = getattr(fallback, "dimension", None)
        return int(dim) if dim else None

    def _provider_dimension(self) -> Optional[int]:
        if self._dimension_provider is None:
            return None
        try:
            dim = self._dimension_provider()
        except Exception:
            return None
        return int(dim) if dim else None

    @staticmethod
    def _is_non_fallback_dim(dim: Optional[int], fallback_dim: Optional[int]) -> bool:
        return bool(dim) and (fallback_dim is None or int(dim) != fallback_dim)

    def _scoped_existing_dims(self, repo_ids: Sequence[str]) -> Set[int]:
        unique_ids = sorted(set(repo_ids))
        dims: Set[int] = set()
        if not unique_ids:
            return dims
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            for batch in _chunked(unique_ids, _SQL_IN_BATCH):
                placeholders = ",".join("?" for _ in batch)
                rows = cursor.execute(
                    f"SELECT DISTINCT dim FROM chunk_vectors WHERE repo_id IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders only
                    batch,
                ).fetchall()
                for (dim_val,) in rows:
                    if dim_val:
                        dims.add(int(dim_val))
        return dims

    def _initial_strict_state(
        self, repo_ids: Optional[Sequence[str]] = None
    ) -> Tuple[bool, Optional[int], Optional[int]]:
        """Compute initial (strict_mode, non_fallback_provider_dim, fallback_dim) for batch writes."""
        fallback_dim = self._fallback_dimension()
        provider_dim = self._provider_dimension()
        non_fallback_provider_dim = (
            provider_dim
            if self._is_non_fallback_dim(provider_dim, fallback_dim)
            else None
        )
        engine = self.embedding_engine
        engine_resolved = bool(getattr(engine, "_dim_resolved", False))
        engine_dim = getattr(engine, "_dim", None) if engine_resolved else None

        existing_non_fallback = False
        if repo_ids:
            existing_dims = self._scoped_existing_dims(repo_ids)
            existing_non_fallback = any(
                self._is_non_fallback_dim(d, fallback_dim) for d in existing_dims
            )

        strict_mode = bool(
            non_fallback_provider_dim
            or existing_non_fallback
            or (engine_resolved and self._is_non_fallback_dim(engine_dim, fallback_dim))
        )
        return strict_mode, non_fallback_provider_dim, fallback_dim

    def _encode_texts(
        self, texts: Sequence[str], field_type: str, strict: bool = False
    ) -> List[List[float]]:
        if not texts:
            return []
        engine = self.embedding_engine
        if _has_real_method(engine, "encode_batch"):
            if strict and _supports_strict(engine.encode_batch):
                return list(
                    engine.encode_batch(list(texts), field_type=field_type, strict=True)
                )
            return list(engine.encode_batch(list(texts), field_type=field_type))

        encode_fn = engine.encode_text
        if strict and _supports_strict(encode_fn):
            return [encode_fn(t, field_type=field_type, strict=True) for t in texts]
        return [encode_fn(t, field_type=field_type) for t in texts]

    def _validate_and_pack_batch(
        self,
        chunks: Sequence[CodeChunk],
        strict: bool,
        expected_dim: Optional[int],
    ) -> Tuple[List[Tuple[Any, ...]], int]:
        """Encode signature/body vectors for *chunks* in batch, validate uniform non-empty dimensions, and pack rows."""
        sig_texts = [self._extract_signature_text(c) for c in chunks]
        body_texts = [self._extract_body_text(c) for c in chunks]
        sig_vecs = self._encode_texts(sig_texts, field_type="signature", strict=strict)
        body_vecs = self._encode_texts(body_texts, field_type="body", strict=strict)

        if len(sig_vecs) != len(chunks) or len(body_vecs) != len(chunks):
            raise RuntimeError(
                f"Embedding batch count mismatch: expected {len(chunks)}, "
                f"got sig={len(sig_vecs)}, body={len(body_vecs)}"
            )

        vector_rows: List[Tuple[Any, ...]] = []
        batch_dim = expected_dim
        for chunk, sig_vec, body_vec in zip(chunks, sig_vecs, body_vecs):
            if not sig_vec or not body_vec:
                raise RuntimeError(
                    f"Empty embedding vector returned for chunk '{chunk.chunk_id}'"
                )
            if len(sig_vec) != len(body_vec):
                raise RuntimeError(
                    f"Mismatched signature/body vector dimensions for chunk '{chunk.chunk_id}': "
                    f"sig={len(sig_vec)}, body={len(body_vec)}"
                )
            dim = len(sig_vec)
            if batch_dim is None:
                batch_dim = dim
            elif dim != batch_dim:
                raise RuntimeError(
                    f"Inconsistent embedding vector dimension for chunk '{chunk.chunk_id}': "
                    f"expected {batch_dim}, got {dim}"
                )
            vector_rows.append(
                _pack_vector_row(chunk.chunk_id, chunk.repo_id, sig_vec, body_vec)
            )

        assert batch_dim is not None
        return vector_rows, batch_dim

    def add_chunks(self, chunks: List[CodeChunk], batch_size: int = 64):
        if not chunks:
            return

        step = max(1, batch_size)
        strict_mode, non_fallback_provider_dim, fallback_dim = (
            self._initial_strict_state(repo_ids=[c.repo_id for c in chunks])
        )

        meta_rows = [_chunk_to_meta_row(chunk) for chunk in chunks]
        vector_rows: List[Tuple[Any, ...]] = []
        op_dim: Optional[int] = non_fallback_provider_dim

        for start in range(0, len(chunks), step):
            batch_chunks = chunks[start : start + step]
            batch_vec_rows, batch_dim = self._validate_and_pack_batch(
                batch_chunks, strict=strict_mode, expected_dim=op_dim
            )
            op_dim = batch_dim
            if not strict_mode and self._is_non_fallback_dim(op_dim, fallback_dim):
                strict_mode = True
            vector_rows.extend(batch_vec_rows)

        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            _upsert_meta_rows(cursor, meta_rows)
            _upsert_vector_rows(cursor, vector_rows)
            conn.commit()
        self._invalidate_cache()

    def delete_repo_chunks(self, repo_id: str):
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM chunk_vectors WHERE repo_id = ?", (repo_id,))
            cursor.execute("DELETE FROM chunks_meta WHERE repo_id = ?", (repo_id,))
            conn.commit()
        self._invalidate_cache()

    def delete_file_chunks(self, repo_id: str, file_path: str) -> List[str]:
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT chunk_id FROM chunks_meta WHERE repo_id = ? AND file_path = ?",
                (repo_id, file_path),
            )
            chunk_ids = [row[0] for row in cursor.fetchall()]
            if chunk_ids:
                for batch in _chunked(chunk_ids, _SQL_IN_BATCH):
                    placeholders = ",".join("?" for _ in batch)
                    cursor.execute(
                        f"DELETE FROM chunk_vectors WHERE chunk_id IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders only
                        batch,
                    )
                cursor.execute(
                    "DELETE FROM chunks_meta WHERE repo_id = ? AND file_path = ?",
                    (repo_id, file_path),
                )
            conn.commit()
        if chunk_ids:
            self._invalidate_cache()
        return chunk_ids

    def search_vector(
        self,
        query: str,
        repo_ids: Optional[List[str]] = None,
        limit: int = 15,
        sig_weight: float = 0.6,
    ) -> List[Tuple[CodeChunk, float]]:
        """
        Two-stage dual-vector semantic search combining RAM Hamming shortlisting
        with exact float16 Signature and Body dot-product rescoring.
        """
        if limit <= 0:
            return []
        encoded = encode_dual_query(self.embedding_engine, query, _has_real_method)
        if encoded is None:
            return []
        query_sig_vec, query_body_vec = encoded
        dual_query = DualQuery(
            sig_vec=query_sig_vec,
            body_vec=query_body_vec,
            sig_weight=sig_weight,
            limit=limit,
        )
        q_sign_ints = (
            bits_to_int(pack_sign_bits(query_sig_vec)),
            bits_to_int(pack_sign_bits(query_body_vec)),
        )
        repo_filter = set(repo_ids) if repo_ids else None

        shortlist_ids = shortlist_hamming_candidates(
            self._get_hamming_entries(),
            repo_filter,
            dual_query,
            q_sign_ints,
        )
        if not shortlist_ids:
            return []

        rescore_ops = F16RescoreOps(
            l2_normalize=_l2_normalize,
            unpack_f16=unpack_f16,
            chunked=_chunked,
            sql_in_batch=_SQL_IN_BATCH,
        )
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            top_scored = rescore_f16_candidates(
                cursor,
                shortlist_ids,
                dual_query,
                _np,
                rescore_ops,
            )
            if not top_scored:
                return []
            chunk_by_id = hydrate_chunks_by_id(
                cursor,
                [cid for cid, _ in top_scored],
                _META_COLUMNS,
                _row_to_chunk,
                _SQL_IN_BATCH,
            )

        return [
            (chunk_by_id[cid], score) for cid, score in top_scored if cid in chunk_by_id
        ]

    def get_chunk(self, chunk_id: str) -> Optional[CodeChunk]:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT {_META_COLUMNS} FROM chunks_meta WHERE chunk_id = ?",  # nosec B608  # parameterized '?' placeholder; static column tuple
                (chunk_id,),
            ).fetchone()
        return _row_to_chunk(row) if row else None

    def count_chunks(self, repo_id: Optional[str] = None) -> int:
        with contextlib.closing(self._connect()) as conn:
            if repo_id:
                row = conn.execute(
                    "SELECT COUNT(*) FROM chunks_meta WHERE repo_id = ?", (repo_id,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM chunks_meta").fetchone()
        return int(row[0]) if row else 0

    def list_indexed_repo_ids(self) -> List[str]:
        """Repositories that currently have dense vectors stored."""
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute("SELECT DISTINCT repo_id FROM chunk_vectors").fetchall()
        return [row[0] for row in rows]

    def list_indexed_files(self) -> List[Tuple[str, str]]:
        """Source paths represented by chunks, even before hash commit."""
        with contextlib.closing(self._connect()) as conn:
            return conn.execute(
                "SELECT DISTINCT repo_id, file_path FROM chunks_meta"
            ).fetchall()

    def get_body_vectors(self, chunk_ids: List[str]) -> Dict[str, Tuple[float, ...]]:
        """Fetch and unpack L2-normalized float16 body vectors for *chunk_ids*."""
        if not chunk_ids:
            return {}
        unique_ids = list(dict.fromkeys(chunk_ids))
        vectors: Dict[str, Tuple[float, ...]] = {}
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            for batch in _chunked(unique_ids, _SQL_IN_BATCH):
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT chunk_id, body_f16 FROM chunk_vectors WHERE chunk_id IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders only
                    batch,
                )
                for chunk_id, body_blob in cursor.fetchall():
                    vectors[chunk_id] = unpack_f16(body_blob)
        return vectors

    def reembed_repo(
        self,
        repo_id: str,
        progress_callback: Optional[Any] = None,
        batch_size: int = 64,
    ) -> Dict[str, Any]:
        """
        Rebuilds dense vectors for a repository from the chunks already stored.

        Chunk text, symbol graph, and lexical index are model-independent and are
        left untouched: this is an embedding-only pass, not a re-parse.
        """
        with contextlib.closing(self._connect()) as conn:
            chunk_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT chunk_id FROM chunks_meta WHERE repo_id = ?", (repo_id,)
                ).fetchall()
            ]

        total = len(chunk_ids)
        processed = 0
        dimension: Optional[int] = None
        strict_mode, non_fallback_provider_dim, fallback_dim = (
            self._initial_strict_state(repo_ids=None)
        )
        expected_dim: Optional[int] = non_fallback_provider_dim
        all_updates: List[Tuple[Any, ...]] = []
        step = max(1, batch_size)

        try:
            for start in range(0, total, step):
                batch_ids = chunk_ids[start : start + step]
                rows: List[Tuple[Any, ...]] = []
                with contextlib.closing(self._connect()) as conn:
                    cursor = conn.cursor()
                    for id_slice in _chunked(batch_ids, _SQL_IN_BATCH):
                        placeholders = ",".join("?" for _ in id_slice)
                        cursor.execute(
                            f"SELECT {_META_COLUMNS} FROM chunks_meta WHERE chunk_id IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders; static column tuple
                            id_slice,
                        )
                        rows.extend(cursor.fetchall())

                chunks = [_row_to_chunk(row) for row in rows]
                if chunks:
                    updates, batch_dim = self._validate_and_pack_batch(
                        chunks, strict=strict_mode, expected_dim=expected_dim
                    )
                    expected_dim = batch_dim
                    dimension = batch_dim
                    if not strict_mode and self._is_non_fallback_dim(
                        dimension, fallback_dim
                    ):
                        strict_mode = True
                    all_updates.extend(updates)

                processed += len(rows)
                if progress_callback:
                    progress_callback(
                        processed,
                        total,
                        f"Re-embedding '{repo_id}' ({processed}/{total} chunks)",
                        "reembed",
                    )

            if all_updates:
                with contextlib.closing(self._connect()) as conn:
                    cursor = conn.cursor()
                    _upsert_vector_rows(cursor, all_updates)
                    conn.commit()
        finally:
            if total > 0:
                self._invalidate_cache()

        return {"repo_id": repo_id, "chunks": processed, "dimension": dimension}
