# Spec Delta: repository-sync

## ADDED Requirements

### Requirement: Fast incremental repository scanning via racy-safe mtime/size and clean git diff

Repository synchronization SHALL capture the previously recorded commit hash before updating the repository's current commit and pass it into repository scanning.

When `force` is false on a Git repository with valid 40- or 64-character hexadecimal `previous_commit` and current `commit_hash` values and non-empty prior `file_hashes` metadata, repository scanning SHALL inspect `git status --porcelain` and proceed with the Git diff fast path ONLY when standard output is strictly empty (`""`). If `previous_commit == commit_hash` on a clean checkout, scanning SHALL verify previously indexed entries against missing files, ignore rules, and protected-file rules and return `([], {}, deleted)` without traversing the filesystem. If `previous_commit != commit_hash` on a clean checkout, scanning SHALL evaluate `git diff --name-status` between `previous_commit` and `commit_hash`, mapping `A`, `M`, `T`, `D`, `R*`, and `C*` paths into added, modified, and deleted sets while enforcing `.gitignore`/default ignore rules, protected-file exclusions, and `MAX_FILE_SIZE_BYTES`; any dirty status, `.gitignore` change, unrecognized diff status, or Git command failure SHALL fall back cleanly to directory traversal.

During directory traversal (`os.walk`) when `force` is false, scanning SHALL load prior `(sha256, last_modified, size_bytes)` metadata and reuse the prior `sha256` without reading or hashing file contents ONLY when `size_bytes` matches exactly, `abs(st_mtime - last_modified) < 1e-6`, and `(now - st_mtime) > 1.0`; files inside the 1.0-second racy window, with changed metadata, or scanned with `force=True` SHALL always be read and SHA-256 hashed.

#### Scenario: Clean Git checkout with unchanged HEAD skips directory walk

- **WHEN** a Git repository is synchronized with `force=False`, `previous_commit == commit_hash`, non-empty prior `file_hashes`, and `git status --porcelain` returns strictly empty output
- **THEN** scanning verifies existing indexed paths against missing, ignored, or protected entries and returns `([], {}, deleted)` without walking or reading unchanged source files

#### Scenario: Clean Git checkout with updated HEAD classifies diffed files accurately

- **WHEN** a Git repository advances cleanly from `previous_commit` to a new `commit_hash` with `git status --porcelain` strictly empty and `git diff --name-status` reporting added, modified, type-changed, deleted, renamed, and copied files
- **THEN** scanning classifies only affected eligible paths into added, modified (with new SHA-256), and deleted outputs while applying ignore rules, protected-file guards, and `MAX_FILE_SIZE_BYTES`

#### Scenario: Dirty working tree, mocked status output, or Git failure falls back to traversal

- **WHEN** `git status --porcelain` returns any non-empty output (including dirty working trees or mocked commit hashes), `.gitignore` changed in the diff, prior metadata is empty, commits are missing or invalid hex, `force=True`, or Git diff fails
- **THEN** scanning falls back transparently to `os.walk` and detects all working-tree changes without skipping files or failing sync

#### Scenario: Directory traversal skips hashing outside the racy window and re-hashes recent edits

- **WHEN** directory traversal visits a previously indexed file whose `size_bytes` and `last_modified` (`abs(diff) < 1e-6`) match prior metadata
- **THEN** scanning reuses the stored SHA-256 without opening or hashing the file when `(now - st_mtime) > 1.0`, and reads and re-hashes the file whenever `(now - st_mtime) <= 1.0` or `force=True`
