"""Embedding engine readiness checks and interactive Ollama model pulling."""

import sys
from typing import Any

from ..indexer.embeddings import (
    AdvancedSubwordNeuralEngine,
    OMLXEmbeddingEngine,
)
from ..service import MultiRepoRAGService


def _dim_suffix(status: dict[str, Any]) -> str:
    dim = status.get("dimension")
    return f" (dim={dim})" if dim else " (dimension resolved on first use)"


def _check_omlx_engine(engine: Any) -> None:
    status = engine.ensure_model_ready()
    if status.get("ok"):
        print(f"✅ oMLX Embedding Model Ready: '{engine.model}'{_dim_suffix(status)}")
        return
    base_url = getattr(engine, "base_url", getattr(engine, "host", ""))
    if not engine.is_server_online():
        print(f"\n⚠️  oMLX Connection Notice: oMLX server is offline at {base_url}")
        print(
            "   Using built-in syntax-weighted offline encoder until oMLX is started "
            "(`omlx serve` or `--auto-start-runtime`).\n"
        )
        return
    print(
        f"\n⚠️  oMLX Model Notice: '{engine.model}' is not available in oMLX at {base_url}."
    )
    if status.get("reason"):
        print(f"   {status['reason']}\n")


def _should_pull_ollama_model(model_name: str, auto_pull: bool) -> bool:
    if auto_pull:
        return True
    if not sys.stdin.isatty():
        return False
    try:
        ans = (
            input(f"   Would you like to pull '{model_name}' now? [Y/n]: ")
            .strip()
            .lower()
        )
        return ans in ("", "y", "yes")
    except (KeyboardInterrupt, EOFError):
        return False


def _pull_progress(msg: str, completed: int, total: int) -> None:
    if total > 0:
        pct = int((completed / total) * 100)
        mb_c = completed / (1024 * 1024)
        mb_t = total / (1024 * 1024)
        sys.stdout.write(f"\r   [{pct:3d}%] {msg}: {mb_c:.1f} MB / {mb_t:.1f} MB")
    else:
        sys.stdout.write(f"\r   {msg:<60}")
    sys.stdout.flush()


def _pull_ollama_model(engine: Any) -> None:
    print(f"📥 Pulling '{engine.model}' from Ollama library...")
    ok = engine.pull_model(progress_callback=_pull_progress)
    print()
    if ok:
        print(f"✅ Successfully downloaded '{engine.model}'!\n")
    else:
        print(
            f"❌ Failed to download '{engine.model}'. Using offline fallback encoder.\n"
        )


def _check_ollama_engine(engine: Any, auto_pull: bool) -> None:
    status = engine.ensure_model_ready()
    if status.get("ok"):
        print(f"✅ Ollama Embedding Model Ready: '{engine.model}'{_dim_suffix(status)}")
        return
    if not engine.is_server_online():
        print(
            f"\n⚠️  Ollama Connection Notice: Ollama server is offline at {engine.host}"
        )
        print(
            "   Using built-in syntax-weighted offline encoder until Ollama is started (`ollama serve`).\n"
        )
        return
    if not status.get("can_pull"):
        return
    print(
        f"\n⚠️  Ollama Model Notice: '{engine.model}' is not installed in local Ollama."
    )
    if _should_pull_ollama_model(engine.model, auto_pull):
        _pull_ollama_model(engine)
    else:
        pull_cmd = status.get("pull_command", f"ollama pull {engine.model}")
        print(f"   To download later, run: `{pull_cmd}`\n")


def check_and_ensure_embedding_engine(
    service: MultiRepoRAGService, auto_pull: bool = False
) -> None:
    """Verify the configured embedding engine is ready and optionally pull missing models."""
    engine = service.embedding_engine
    if (
        isinstance(engine, OMLXEmbeddingEngine)
        or getattr(engine, "_runtime_label", None) == "oMLX"
    ):
        _check_omlx_engine(engine)
        return

    if hasattr(engine, "ensure_model_ready"):
        _check_ollama_engine(engine, auto_pull=auto_pull)
        return

    if isinstance(engine, AdvancedSubwordNeuralEngine) or getattr(
        service, "embedding_provider", None
    ) in ("offline", "subword"):
        dim = getattr(engine, "dimension", 384)
        print(
            f"ℹ️  Offline CPU Encoder Ready: '{engine.__class__.__name__}' "
            f"(dim={dim}, zero external runtime required)"
        )
