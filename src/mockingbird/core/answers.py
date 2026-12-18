"""Answer lookup: replay from cache or generate through the auto CLI."""

import json
import time

from ..ui import dashboard
from . import agent, log, state, store


def get_answer(api, path, req, rid, destination):
    """Returns (answer or error dict, source): CACHE or FRESH."""
    with store.cache_lock(store.request_key(req, api, destination)):
        return _get_answer(api, path, req, rid, destination)


def _get_answer(api, path, req, rid, destination):
    cf = store.cache_file(req, api, destination)
    if cf and cf.exists():
        log.log(f"{rid} replayed from cache")
        data = json.loads(cf.read_text())
        return dashboard.cached_answer(data), "CACHE"
    if cf and state.REPLAY and state.LEGACY_DESTINATION == destination and destination is not None:
        old_key = store.legacy_request_key(req, api)
        old_file = cf.parent / (old_key + ".json")
        try:
            data = json.loads(old_file.read_text())
            if not isinstance(data, dict):
                raise ValueError("invalid fixture")
            metadata = data.get("meta", {})
            if not isinstance(metadata, dict):
                raise ValueError("invalid fixture metadata")
            for name, expected in (("api", api), ("backend", state.AUTO or "none"), ("namespace", state.NAMESPACE)):
                if name in metadata and metadata[name] != expected:
                    raise ValueError("fixture metadata mismatch")
            ans = dashboard.cached_answer(data)
            if not isinstance(ans, dict) or "error" in ans:
                raise ValueError("invalid fixture answer")
            agent.parse_answer(json.dumps(ans))
            store.write_new(cf, {"meta": {**metadata, "migrated_from": old_key}, "answer": ans})
            return dashboard.cached_answer(json.loads(cf.read_text())), "CACHE"
        except (OSError, ValueError, TypeError):
            pass
    if state.REPLAY:
        return {"error": "offline replay cache miss", "status": 409}, "CACHE"
    if not state.AUTO:
        return {
            "error": "no answering model configured (use --model/--provider, --auto, --replay or --real)",
            "status": 500,
        }, "FRESH"
    ans = agent.run_auto(api, req, rid)
    if cf and ans is not None and "error" not in ans:  # never cache failures
        cf.parent.mkdir(parents=True, exist_ok=True)
        (cf.parent / ".gitignore").write_text("*\n")  # answers may echo test data: opt in to committing them
        store.write(
            cf,
            {
                "meta": {
                    "saved": time.time(),
                    "model": str(req.get("model", "")),
                    "api": api,
                    "project": state.PROJECT,
                    "asked": store.asked_text(req),
                    "label": store.describe(ans),
                    "backend": state.AUTO or "none",
                    "namespace": state.NAMESPACE,
                    **({"replay_scope": state.REPLAY_SCOPE} if state.REPLAY_SCOPE else {}),
                },
                "answer": ans,
            },
        )
    return ans, "FRESH"
