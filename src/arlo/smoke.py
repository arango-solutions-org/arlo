"""
Smoke test: a few known questions, asked after every load.

Each question lists words the answer should contain (any one of each group).
It catches a broken retriever, empty partitions or a wrong version filter;
it is not a quality benchmark.
"""
from __future__ import annotations

from collections.abc import Callable

import yaml

from .settings import REPO_ROOT, Settings, get_settings

Log = Callable[[str], None]


def run_smoke_tests(settings: Settings | None = None, log: Log = print, path=None) -> dict:
    from .query import QueryService

    settings = settings or get_settings()
    if path is None:
        # Next to sources.yaml (/app/config in the image); the repository's config/ otherwise.
        path = settings.sources_file.parent / "smoke_questions.yaml"
        if not path.is_file():
            path = REPO_ROOT / "config" / "smoke_questions.yaml"
    if not path.is_file():
        return {"skipped": "no smoke_questions.yaml"}
    tests = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    service = QueryService(settings)
    loaded = set(service.version_map()["categories"])
    passed, failed, skipped = 0, [], 0
    log("== smoke test")
    for test in tests:
        needs = set(test.get("needs_categories", []))
        if needs and not needs <= loaded:
            skipped += 1
            continue
        try:
            result = service.ask(test["question"], version=test.get("version"), style="Answer in at most 120 words.")
        except Exception as exc:
            failed.append({"question": test["question"], "error": str(exc)})
            log(f"   FAIL {test['question']}: {exc}")
            continue
        answer = result["answer"].lower()
        missing = [group for group in test.get("expect_any", []) if not any(w.lower() in answer for w in group)]
        if missing:
            failed.append({"question": test["question"], "missing": missing, "answer": result["answer"][:500]})
            log(f"   FAIL {test['question']}: expected one of {missing}")
        else:
            passed += 1
            log(f"   ok   {test['question']}")
    log(f"   {passed} passed, {len(failed)} failed, {skipped} skipped (their categories are not loaded)")
    return {"passed": passed, "failed": failed, "skipped": skipped}
