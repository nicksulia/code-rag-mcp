"""Interactive TTY runtime/model selection prompts and provenance warnings."""

from collections.abc import Callable
from typing import Any

from ..indexer.embeddings import (
    DEFAULT_OLLAMA_EMBEDDING_MODEL,
    DEFAULT_OMLX_EMBEDDING_MODEL,
)


def _format_provenance_lines(provenance: dict[str, dict[str, Any]]) -> list[str]:
    if not provenance:
        return []
    pairs = sorted(
        {
            (
                str(info.get("provider") or "unknown"),
                str(info.get("model") or "default"),
            )
            for info in provenance.values()
            if isinstance(info, dict)
        }
    )
    if not pairs:
        return []
    summary = ", ".join(f"{prov}/{model}" for prov, model in pairs)
    return [f"📚 Existing index provenance ({len(provenance)} repo(s)): {summary}"]


def _warn_if_provenance_differs(
    provenance: dict[str, dict[str, Any]],
    provider: str,
    model: str | None,
    output_fn: Callable[[str], None],
) -> None:
    if not provenance:
        return
    entries = [info for info in provenance.values() if isinstance(info, dict)]
    if not entries:
        return
    existing_providers = {
        str(info.get("provider")).strip().lower()
        for info in entries
        if info.get("provider")
    }
    if existing_providers and provider not in existing_providers:
        output_fn(
            f"⚠️  Provenance warning: existing index uses {sorted(existing_providers)}; "
            f"selecting '{provider}' will trigger dense re-embedding of indexed repositories."
        )
        return

    if model:
        existing_models = {
            str(info.get("model")).strip()
            for info in entries
            if str(info.get("provider") or "").strip().lower() == provider
            and info.get("model")
        }
        if existing_models and model not in existing_models:
            output_fn(
                f"⚠️  Provenance warning: existing '{provider}' index uses model "
                f"{sorted(existing_models)}; selecting '{model}' will trigger dense re-embedding."
            )


def _recommended_model_index(models: list[str], provider: str) -> int:
    default_name = (
        DEFAULT_OMLX_EMBEDDING_MODEL
        if provider == "omlx"
        else DEFAULT_OLLAMA_EMBEDDING_MODEL
    ).lower()
    for idx, name in enumerate(models):
        low = name.lower()
        if low == default_name or default_name in low or low in default_name:
            return idx
    for idx, name in enumerate(models):
        if "embed" in name.lower():
            return idx
    return 0


def _prompt_provider_choice(
    probe: dict[str, Any],
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> str:
    omlx_info = probe["omlx"]
    ollama_info = probe["ollama"]

    if omlx_info["online"]:
        omlx_status = (
            f"running at {omlx_info['base_url']} ({len(omlx_info['models'])} model(s))"
        )
    elif omlx_info["binary"]:
        omlx_status = f"stopped (auto-start via {omlx_info['binary']})"
    else:
        omlx_status = f"offline at {omlx_info['base_url']} (binary not found)"

    if ollama_info["online"]:
        ollama_status = (
            f"running at {ollama_info['host']} ({len(ollama_info['models'])} model(s))"
        )
    elif ollama_info["binary"]:
        ollama_status = f"stopped at {ollama_info['host']} (`ollama serve`)"
    else:
        ollama_status = f"offline at {ollama_info['host']}"

    if omlx_info["online"]:
        default_num = "1"
    elif ollama_info["online"]:
        default_num = "2"
    elif omlx_info["binary"]:
        default_num = "1"
    else:
        default_num = "3"

    output_fn("Select embedding runtime:")
    output_fn(f"  [1] oMLX   — {omlx_status}")
    output_fn(f"  [2] Ollama — {ollama_status}")
    output_fn("  [3] Offline CPU (subword) — zero external runtime required")

    mapping = {
        "1": "omlx",
        "omlx": "omlx",
        "2": "ollama",
        "ollama": "ollama",
        "3": "offline",
        "offline": "offline",
        "subword": "offline",
    }
    for _ in range(3):
        raw = input_fn(f"Choice [1-3] (default {default_num}): ").strip().lower()
        chosen = mapping.get(default_num if raw == "" else raw)
        if chosen is not None:
            return chosen
        output_fn("Please enter 1, 2, or 3.")
    raise ValueError("Invalid runtime selection.")


def _prompt_model_choice(
    provider: str,
    models: list[str],
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> str:
    rec_idx = _recommended_model_index(models, provider)
    default_model = models[rec_idx]
    output_fn(f"\nAvailable {provider} models:")
    for idx, model_name in enumerate(models, start=1):
        suffix = " (recommended)" if (idx - 1) == rec_idx else ""
        output_fn(f"  [{idx}] {model_name}{suffix}")

    for _ in range(3):
        raw = input_fn(
            f"Select model [1-{len(models)}] (Enter for '{default_model}'): "
        ).strip()
        if raw == "":
            return default_model
        if raw in models:
            return raw
        try:
            idx = int(raw)
        except ValueError:
            idx = -1
        if 1 <= idx <= len(models):
            return models[idx - 1]
        output_fn(f"Please enter a number between 1 and {len(models)}.")
    return default_model


def _maybe_prompt_model(
    provider: str,
    runtime_info: dict[str, Any],
    prompt_ctx: dict[str, Any],
) -> str | None:
    env_var = "OMLX_EMBEDDING_MODEL" if provider == "omlx" else "OLLAMA_EMBEDDING_MODEL"
    explicit_model = prompt_ctx["explicit_model"]
    pinned_model = explicit_model or (prompt_ctx["env_map"].get(env_var) or "").strip()
    if pinned_model or len(runtime_info["models"]) <= 1:
        return explicit_model
    selected = _prompt_model_choice(
        provider,
        runtime_info["models"],
        prompt_ctx["input_fn"],
        prompt_ctx["output_fn"],
    )
    _warn_if_provenance_differs(
        prompt_ctx["provenance"], provider, selected, prompt_ctx["output_fn"]
    )
    return selected
