# .agent/conftest.py
#
# Loose standalone scripts in this directory that must never be imported by
# pytest collection. They execute at module level (no test functions) and
# test_final_roadmap.py / test_syntax_guardrail.py run `git reset --hard`
# against the repository, which would silently discard uncommitted work.
# Run them directly instead, e.g.:  cd .agent && python test_final_roadmap.py
import os
import sys

# Tests import .agent modules top-level (rootdir) and repository_intelligence,
# which lives next to .agent; make both importable regardless of which test
# file happens to be collected first.
_AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (_AGENT_DIR, os.path.dirname(_AGENT_DIR)):
    if _p not in sys.path:
        sys.path.append(_p)

collect_ignore = [
    # Destructive: run `git reset --hard` at import time (also self-guarded).
    "test_final_roadmap.py",
    "test_syntax_guardrail.py",
    # Not pytest tests: module-level scripts with no test functions.
    "test_chunker.py",
    "test_retriever.py",   # stale: uses CodeRetriever.vector_store, which no longer exists
    # Deliberately invalid Python, a fixture for test_syntax_guardrail.py.
    "syntax_test.py",
]
