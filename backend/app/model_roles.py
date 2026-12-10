"""Which model runs which kind of work.

Two knobs (`image_model`, `text_model`) were too coarse: everything without a
photo shared one model, whether it was a cheap web-search lookup repeated
hundreds of times or a judgement over the user's whole vault. Work now falls
into three ROLES:

  vision     reading a label or photo — and nothing else. The one job that needs
             images; a vision model is the wrong instrument for the rest.
  research   web search + strict JSON, many small calls: capture extraction and
             enrichment, the per-field detail workers, pairing profiles.
  reasoning  judgement and long context, few calls: chat over the vault, the
             detail reviewer, free-form maintenance plans, lookup answers.

Resolution, most specific first:
  0. the homelab LLM manager's pick for the role    (see managed_model)
  1. the Admin tab's choice for the role            (relay -> `{role}_model`)
  2. the Admin tab's legacy choice                  (`image_model` / `text_model`)
  3. config.yaml's `{role}_model`
  4. config.yaml's legacy `image_model` / `text_model`

One function, used by the worker (jobs from the phone app) AND by taster-admin
(the web page), so the same operation runs on the same model whichever front end
started it.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

from app.config import Settings
from app.llm_client import resolve as resolve_llm

logger = logging.getLogger("worker.models")

ROLES = ("vision", "research", "reasoning")
ROLES_KEYS = tuple(f"{r}_model" for r in ROLES)
_LEGACY = {"vision": "image_model", "research": "text_model", "reasoning": "text_model"}


#: The homelab LLM manager's task name for each role.
_MANAGER_TASK = {"vision": "photo", "research": "research", "reasoning": "reasoning"}
_MANAGER_TTL_S = 60.0
_managed: dict[str, tuple[float, str | None]] = {}


def managed_model(role: str) -> str | None:
    """The model the homelab LLM manager picks for `role`, or None to use this
    app's own settings.

    Asked at most once a minute per role -- including a failed ask, so an outage
    costs one short timeout a minute rather than one per job -- and a manager
    that is down falls back to its last answer on disk (llm_client). A change
    there therefore applies within a minute, without a restart.
    """
    now = time.monotonic()
    hit = _managed.get(role)
    if hit and now - hit[0] < _MANAGER_TTL_S:
        return hit[1]
    answer = resolve_llm("taster", _MANAGER_TASK[role], os.environ.get("ADMIN_DATA_DIR", "/data"))
    step = ((answer or {}).get("chain") or [{}])[0]
    model = step.get("model") if step.get("provider") in ("openrouter", "mistral") else None
    if model and (not hit or hit[1] != model):
        logger.info("model for %s from the LLM manager (%s): %s", role, answer["source"], model)
    _managed[role] = (now, model or None)
    return model or None


def keep_cache_fresh(period_s: float = 30.0) -> None:
    """Forever: ask the manager for every role, which rewrites the answers on disk.

    Run by taster-admin, the one container here on the network the manager is on.
    The worker is deliberately isolated (relay and CouchDB only), so it never
    asks; it reads the answers this loop leaves in the shared data directory.
    """
    while True:
        for role in ROLES:
            try:
                managed_model(role)
            except Exception:  # never let a registry hiccup end the loop
                logger.exception("LLM manager refresh failed for %s", role)
        time.sleep(period_s)


def model_for_role(settings: Settings, role: str, overrides: dict[str, Any] | None = None) -> str:
    if role not in ROLES:
        raise ValueError(f"unknown model role {role!r}")
    o = overrides or {}
    cfg = settings.models.claude
    return (
        managed_model(role)
        or o.get(f"{role}_model") or o.get(_LEGACY[role])
        or getattr(cfg, f"{role}_model") or getattr(cfg, _LEGACY[role])
    )


def matching_model(settings: Settings, overrides: dict[str, Any] | None = None) -> str | None:
    """The Jev model for pairing matches: the Admin tab's choice, else config.yaml's,
    else None — which tells Jev to use its own default. Jev's models are not in the
    LLM catalog (see jev_models.py)."""
    return (overrides or {}).get("matching_model") or settings.models.claude.matching_model or None


def effort_for_role(settings: Settings, role: str) -> str | None:
    """The role's reasoning effort, or None for the provider's global default."""
    return getattr(settings.models.claude, f"effort_{role}", None)


# ---- the Admin tab's choices, for processes that don't receive them per job ----
# The worker is handed them with every job. taster-admin has no job to carry them,
# so it asks the relay (the one place they are stored), briefly cached.

_CACHE_TTL_S = 60.0
_cache: tuple[float, dict[str, Any]] | None = None


async def admin_overrides(relay: Any) -> dict[str, Any]:
    """The relay's current model choices; {} (config.yaml defaults) if it can't
    be reached — a model-choice lookup must not take an operation down."""
    global _cache
    now = time.monotonic()
    if _cache and now - _cache[0] < _CACHE_TTL_S:
        return _cache[1]
    try:
        data = await relay.get_model_settings()
    except Exception as e:  # noqa: BLE001
        logger.warning("could not read model choices from the relay (%s); using config.yaml", e)
        data = _cache[1] if _cache else {}
    _cache = (now, data)
    return data


def forget_cache() -> None:
    """Drop the cached Admin-tab choices — called after they are changed here, so
    the very next operation sees the new model rather than the one from a minute ago."""
    global _cache
    _cache = None
