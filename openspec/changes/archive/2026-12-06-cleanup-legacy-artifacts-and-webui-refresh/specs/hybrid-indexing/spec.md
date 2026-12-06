# Spec Delta: hybrid-indexing

## ADDED Requirements

### Requirement: Orphaned legacy v1 database cleanup

The system SHALL safely detect and reclaim orphaned v1 index database files inside `data_dir` without risking active v2 indexes, repository checkouts, metadata, or files outside `data_dir`.

- `find_legacy_v1_artifacts(data_dir)` SHALL identify ONLY:
  - `vectors.db` (and `vectors.db-wal`, `vectors.db-shm` sidecars) when `vectors_v2.db` exists inside `data_dir` and passes a read-only SQLite pre-check (non-empty file, `PRAGMA quick_check(1)` returns `ok`, and required tables `chunks_meta` and `chunk_vectors` exist)
  - `lexical.db` (and `lexical.db-wal`, `lexical.db-shm` sidecars) when `bm25f_v2.db` exists inside `data_dir` and passes a read-only SQLite pre-check (non-empty file, `PRAGMA quick_check(1)` returns `ok`, and required tables `chunks_fts` and `fts_chunk_map` exist)
- If a v2 anchor database is missing, empty, corrupted, unreadable, or missing its required v2 tables, its corresponding legacy v1 artifacts SHALL NOT be selected or removed.
- Symlinks pointing outside `data_dir` and active files (`catalog.db`, `graph.db`, `vectors_v2.db`, `bm25f_v2.db`, `index_meta.json`, `.rag-instance.lock`, `repos/`) SHALL NEVER be selected or removed.
- `MultiRepoRAGService.cleanup_legacy_artifacts(dry_run: bool = False)` SHALL return a structured summary (`dry_run`, `candidates` or `removed` entries with `{path, size_bytes}`, and `reclaimed_bytes`), and automatic startup cleanup during `MultiRepoRAGService.__init__` (after v2 stores initialize) SHALL reclaim orphaned v1 artifacts without failing initialization if a file is missing or locked.
- The CLI SHALL provide `cleanup [--dry-run]` to inspect or remove orphaned v1 artifacts and report reclaimed bytes cleanly.

#### Scenario: Orphaned v1 files are reclaimed only when corresponding v2 databases exist

- **WHEN** `data_dir` contains `vectors_v2.db`, `bm25f_v2.db`, `vectors.db`, `lexical.db`, and sidecar `-wal`/`-shm` files, versus when `vectors_v2.db` is absent
- **THEN** `cleanup_legacy_artifacts()` removes `vectors.db` (and its sidecars) and `lexical.db` (and its sidecars) ONLY when their respective v2 database exists, leaving `catalog.db`, `graph.db`, `vectors_v2.db`, `bm25f_v2.db`, `index_meta.json`, `.rag-instance.lock`, and `repos/` intact

#### Scenario: Dry-run cleanup reports candidates and bytes without deleting files

- **WHEN** a user invokes `python3 main.py cleanup --dry-run` or `service.cleanup_legacy_artifacts(dry_run=True)`
- **THEN** the response reports matching orphaned v1 artifacts and total reclaimable bytes while leaving all files untouched on disk
