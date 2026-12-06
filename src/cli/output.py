"""Shared CLI formatting and progress output helpers."""

import sys
from typing import Any

from ..ingestion.repo_manager import safe_operation_error


def print_repository_failure(
    error: Exception, repo_id: Any = None, configuration_operation: bool = False
) -> None:
    safe = safe_operation_error(error, repo_id)
    context = f" [{safe.code}" + (f", {safe.phase}" if safe.phase else "") + "]"
    print(f"❌ Repository operation failed{context}: {safe}", file=sys.stderr)
    if configuration_operation and safe.config_saved is True:
        print(
            "   Configuration saved; execution failed. Find the saved entry in the catalog to correct or retry it.",
            file=sys.stderr,
        )
    elif configuration_operation and safe.config_saved is False:
        print("   Configuration was not saved.", file=sys.stderr)


def render_progress_bar(current: int, total: int, filename: str, phase: str) -> None:
    if total <= 0:
        return
    pct = int((current / total) * 100)
    bar_width = 30
    filled = int(bar_width * (current / total))
    bar = "█" * filled + "░" * (bar_width - filled)

    clean_fn = filename if len(filename) < 40 else "..." + filename[-37:]
    sys.stdout.write(f"\r  [{bar}] {pct:3d}% ({current}/{total}) | {clean_fn:<40}")
    sys.stdout.flush()
    if current >= total and phase == "index":
        sys.stdout.write("\n")


def print_sync_result_box(
    repo_id: str,
    res: dict[str, Any],
    total_files: int,
) -> None:
    label = (
        "Checkout Indexed (no remote update)"
        if res.get("status") == "indexed_local"
        else "Sync Complete"
    )
    updated_files = res.get("added_files", 0) + res.get("modified_files", 0)
    print("\n┌────────────────────────────────────────────────────────────┐")
    print(f"│ ✅ {label}: {repo_id}")
    print("├────────────────────────────────────────────────────────────┤")
    print(
        f"│ 📦 Files Indexed   : {updated_files} updated / {total_files} total files{' ':<16}│"
    )
    print(
        f"│ 🧩 Code Chunks     : {res.get('total_chunks', 0)} chunks (dim={res.get('embedding_dimension', '?')}){' ':<24}│"
    )
    print(f"│ 🕸️ Extracted Symbols: {res.get('total_symbols', 0)} symbols{' ':<31}│")
    print(f"│ ⏱️ Elapsed Time    : {res.get('elapsed_seconds', 0)}s{' ':<38}│")
    print("└────────────────────────────────────────────────────────────┘")


def _format_bytes(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.2f} KB"
    return f"{num_bytes} bytes"


def _print_cleanup_summary(res: dict[str, Any], dry_run: bool) -> int:
    entries = (
        res.get("candidates", [])
        if dry_run
        else res.get("removed", res.get("candidates", []))
    )
    reclaimed = int(res.get("reclaimed_bytes", 0) or 0)
    formatted_size = _format_bytes(reclaimed)

    if not entries:
        print("✨ No orphaned legacy v1 artifacts found.")
        return 0

    if dry_run:
        print(
            f"🔍 Dry run: found {len(entries)} orphaned legacy v1 artifact(s) "
            f"({formatted_size} reclaimable, {reclaimed} bytes):"
        )
    else:
        print(
            f"🧹 Removed {len(entries)} orphaned legacy v1 artifact(s) "
            f"({formatted_size} reclaimed, {reclaimed} bytes):"
        )

    for item in entries:
        if isinstance(item, dict):
            path_str = item.get("path", "")
            size_val = item.get("size_bytes")
            if size_val is not None:
                print(f"   - {path_str} ({_format_bytes(int(size_val))})")
            else:
                print(f"   - {path_str}")
        else:
            print(f"   - {item}")
    return 0
