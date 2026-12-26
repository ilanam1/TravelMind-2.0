"""Portfolio test profile.

The unmodified test suite lives in ``tests/``. This root conftest only *labels* tests; it never edits, skips or
xfails them. Labels come from ``tests/artifact_dependencies.json`` (node ids that failed in this repository copy
because an intentionally excluded file was missing) and from the ``test_local_*`` file-name convention.

  Standalone profile : pytest -m "not external_artifacts and not git_history and not local_supabase"
  Full suite         : pytest            (needs the original data, evaluation artifacts and local Supabase)

See docs/testing.md.
"""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / "tests" / "artifact_dependencies.json"
_DEPS = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
_LABELS = {name: set(_DEPS.get(name, [])) for name in ("external_artifacts", "git_history", "known_issue")}
_AT_IMPORT = _DEPS.get("external_artifacts_at_import", {})
_IGNORED = []


def pytest_ignore_collect(collection_path, config):
    """Skip a module whose *import* reads an excluded file (it cannot even be collected here); reported in the header."""
    try:
        rel = Path(collection_path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return None
    needed = _AT_IMPORT.get(rel)
    if needed and not (ROOT / needed).exists():
        if rel not in _IGNORED:
            _IGNORED.append(rel)
        return True
    return None


def pytest_collection_modifyitems(config, items):
    for item in items:
        for name, ids in _LABELS.items():
            if item.nodeid in ids:
                item.add_marker(getattr(pytest.mark, name))
        if Path(str(item.fspath)).name.startswith("test_local_"):
            item.add_marker(pytest.mark.local_supabase)


def pytest_report_header(config):
    counts = ", ".join(f"{k}={len(v)}" for k, v in _LABELS.items())
    lines = [f"portfolio labels (tests/artifact_dependencies.json): {counts}"]
    for rel in _IGNORED:
        lines.append(f"portfolio: module not collected because excluded file '{_AT_IMPORT[rel]}' is absent: {rel}")
    return lines
