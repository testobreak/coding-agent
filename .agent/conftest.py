# .agent/conftest.py
#
# Loose standalone scripts in this directory that must never be imported by
# pytest collection. They execute at module level (no test functions) and
# test_final_roadmap.py / test_syntax_guardrail.py run `git reset --hard`
# against the repository, which would silently discard uncommitted work.
# Run them directly instead, e.g.:  cd .agent && python test_final_roadmap.py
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
