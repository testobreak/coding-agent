# tests/test_modify_preview.py
#
# /modify edit pipeline: editor context must reach the engine, edits are returned
# as proposals (disk untouched), failures are reported, and FileManager writes
# preserve line endings.

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.execution_mode import TaskIntentMode
from execution.cursor_engine import CursorEngine
from repository.file_manager import FileManager
from runtime.editor.models import RuntimeContext


class _TempRepo(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="modify_preview_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.fm = FileManager(self.root)
        # Keep FileManager side effects (manifest DB) out of these unit tests
        p = patch("repository_intelligence.manifest.manifest_store.ManifestStore.update_file")
        p.start()
        self.addCleanup(p.stop)

    def write_raw(self, rel, data: bytes):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def read_raw(self, rel) -> bytes:
        with open(os.path.join(self.root, rel), "rb") as f:
            return f.read()

    def engine(self, llm=None):
        services = SimpleNamespace(file_manager=self.fm, state_manager=MagicMock(),
                                   llm=llm or MagicMock(), executor=MagicMock(),
                                   context_assembler=MagicMock())
        return CursorEngine(services)


class TestFileManagerWrites(_TempRepo):

    def test_preserves_crlf_and_lf(self):
        self.write_raw("crlf.py", b"a = 1\r\nb = 2\r\n")
        self.write_raw("lf.py", b"a = 1\nb = 2\n")
        self.fm.write_file("crlf.py", "a = 10\nb = 2\n")
        self.fm.write_file("lf.py", "a = 10\nb = 2\n")
        self.assertEqual(self.read_raw("crlf.py"), b"a = 10\r\nb = 2\r\n")
        self.assertEqual(self.read_raw("lf.py"), b"a = 10\nb = 2\n")

    def test_journal_records_first_original_and_restores(self):
        self.write_raw("x.py", b"orig\r\n")
        self.fm.start_write_journal()
        self.fm.write_file("x.py", "one\n")
        self.fm.write_file("x.py", "two\n")
        self.fm.write_file("new.py", "created\n")
        journal = self.fm.stop_write_journal()
        self.assertEqual(len(journal), 2)
        self.fm.restore_journal(journal)
        self.assertEqual(self.read_raw("x.py"), b"orig\r\n")
        self.assertFalse(os.path.exists(os.path.join(self.root, "new.py")))

    def test_no_journal_when_inactive(self):
        self.write_raw("x.py", b"orig\n")
        self.fm.write_file("x.py", "changed\n")
        self.assertEqual(self.fm.stop_write_journal(), {})


class TestPreviewMode(_TempRepo):

    def _run(self, lane_impl, preview=True):
        eng = self.engine()
        ctx = RuntimeContext(active_file=os.path.join(self.root, "app.py"), cursor_position=(1, 0))
        with patch.object(CursorEngine, "_execute_lane2_symbol_edit", side_effect=lane_impl) as lane:
            out = eng.run("add logging", TaskIntentMode.PATCH, editor_context=ctx, preview=preview)
        return out, lane

    def test_success_returns_proposal_and_leaves_disk_untouched(self):
        self.write_raw("app.py", b"def f():\r\n    return 1\r\n")

        def lane(**kw):
            self.fm.write_file("app.py", "def f():\n    print('hi')\n    return 1\n")
            return "SUCCESS"

        out, lane_mock = self._run(lane)
        self.assertEqual(out["status"], "success")
        self.assertEqual(self.read_raw("app.py"), b"def f():\r\n    return 1\r\n")  # untouched
        prop = out["proposals"][0]
        self.assertEqual(prop["file_path"], os.path.join(os.path.realpath(self.root), "app.py")
                         if os.path.realpath(self.root) != self.root else os.path.join(self.root, "app.py"))
        self.assertIn("print('hi')", prop["proposed_content"])
        self.assertIn("\r\n", prop["proposed_content"])  # line endings preserved in proposal
        self.assertIn("+    print('hi')", out["patch"])
        # editor context reached the lane
        self.assertEqual(lane_mock.call_args.kwargs["editor_context"].active_file,
                         os.path.join(self.root, "app.py"))

    def test_failure_is_reported_and_disk_restored(self):
        self.write_raw("app.py", b"x = 1\n")

        def lane(**kw):
            self.fm.write_file("app.py", "x = (\n")  # half-applied broken edit
            return "FAILED: Stage 1 (Syntax) validation failed"

        out, _ = self._run(lane)
        self.assertEqual(out["status"], "failed")
        self.assertIn("Syntax", out["message"])
        self.assertEqual(out["proposals"], [])
        self.assertEqual(self.read_raw("app.py"), b"x = 1\n")

    def test_success_without_changes(self):
        self.write_raw("app.py", b"x = 1\n")
        out, _ = self._run(lambda **kw: "SUCCESS")
        self.assertEqual(out["status"], "no_changes")

    def test_non_preview_still_writes(self):
        self.write_raw("app.py", b"x = 1\n")

        def lane(**kw):
            self.fm.write_file("app.py", "x = 2\n")
            return "SUCCESS"

        out, _ = self._run(lane, preview=False)
        self.assertEqual(out, "SUCCESS")
        self.assertEqual(self.read_raw("app.py"), b"x = 2\n")


class TestEditorContextRouting(unittest.TestCase):

    def test_run_goal_passes_editor_context_and_forces_edit(self):
        from apps.cursor_runtime import CursorRuntime
        from routing.intent_router import RouteDecision, CostTier
        from context.context_router import ContextBuilderEnum

        ctx = RuntimeContext(active_file="src/a.py")
        decision = RouteDecision(execution_mode=TaskIntentMode.ASSIST,
                                 context_mode=ContextBuilderEnum.REPOSITORY,
                                 confidence=0.9, reason="test", cost_tier=CostTier.CHEAP)
        with patch("runtime.fast_path_router.FastPathRouter.route", return_value=decision) as route, \
             patch("execution.cursor_engine.CursorEngine.run", return_value={"status": "success"}) as run:
            CursorRuntime(MagicMock()).run_goal("explain and fix", editor_context=ctx,
                                                preview=True, force_edit=True)

        self.assertIs(route.call_args.args[1], ctx)            # router saw the editor
        args, kwargs = run.call_args
        self.assertEqual(args[1], TaskIntentMode.PATCH)        # ASSIST forced to an edit
        self.assertIs(kwargs["editor_context"], ctx)
        self.assertTrue(kwargs["preview"])


class TestLane1RetryUsesOriginal(_TempRepo):

    def test_retry_applies_to_original_not_broken_attempt(self):
        self.write_raw("m.py", b"def a():\n    return 1\n\n\ndef b():\n    return 2\n")
        llm = MagicMock()
        llm.chat.side_effect = [
            "def a(:\n    x = 1\n    y = 2\n    return 1",  # broken, and 2 lines longer
            "def a():\n    return 42",                     # repaired
        ]
        eng = self.engine(llm=llm)
        ctx = RuntimeContext(active_file=os.path.join(self.root, "m.py"),
                             selection="def a():\n    return 1",
                             selection_range=((1, 0), (2, 12)))
        result = eng.run("return 42", TaskIntentMode.INLINE, editor_context=ctx)

        self.assertEqual(result, "SUCCESS")
        self.assertEqual(self.read_raw("m.py").decode(),
                         "def a():\n    return 42\n\n\ndef b():\n    return 2\n")


if __name__ == "__main__":
    unittest.main()
