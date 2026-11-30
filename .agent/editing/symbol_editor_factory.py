# editing/symbol_editor_factory.py
#
# Builds a SymbolEditor wired to the collaborators a runtime already owns,
# falling back to fresh instances for anything the runtime does not provide.
# (Moved from the retired engines/patch_engine.py.)

from typing import Any


def build_symbol_editor(runtime) -> Any:
    """Create a ``SymbolEditor`` instance using components from the runtime."""
    # Imported lazily to avoid circular imports.
    from editing.symbol_editor import SymbolEditor
    from repository.git_manager import GitManager
    from execution.validators import ExecutionValidator
    from execution.compile_validator import CompileValidator
    from execution.test_runner import TestRunner
    from analysis.impact_analyzer import ImpactAnalyzer
    from retrieval.service import RetrievalFacade

    executor = getattr(runtime, "executor", None)

    git_manager = getattr(executor, "git", None)
    if git_manager is None and hasattr(runtime, "file_manager"):
        git_manager = GitManager(runtime.file_manager.root)

    validator = getattr(executor, "validator", None)
    if validator is None:
        validator = ExecutionValidator()

    compile_validator = getattr(executor, "compile_validator", None)
    if compile_validator is None and hasattr(runtime, "file_manager"):
        compile_validator = CompileValidator(repo_root=runtime.file_manager.root)

    test_runner = getattr(executor, "tests", None)
    if test_runner is None and hasattr(runtime, "file_manager"):
        test_runner = TestRunner(runtime.file_manager.root)

    impact_analyzer = getattr(executor, "impact_analyzer", None)
    if impact_analyzer is None and hasattr(runtime, "file_manager"):
        impact_analyzer = ImpactAnalyzer(repo_root=runtime.file_manager.root)

    retrieval_pipeline = getattr(executor, "retrieval_pipeline", None)
    if retrieval_pipeline is None:
        try:
            retrieval_pipeline = RetrievalFacade().pipeline
        except Exception:
            retrieval_pipeline = None

    return SymbolEditor(
        file_manager=runtime.file_manager,
        state_manager=runtime.state_manager,
        git_manager=git_manager,
        validator=validator,
        compile_validator=compile_validator,
        test_runner=test_runner,
        impact_analyzer=impact_analyzer,
        retrieval_pipeline=retrieval_pipeline,
        llm=runtime.llm,
    )
