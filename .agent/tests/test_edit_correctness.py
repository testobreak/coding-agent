# tests/test_edit_correctness.py
#
# Regression tests for the edit pipeline's correctness fixes:
#   1. SymbolResolver AST fallback / no-file crash
#   2. PatchApplier ambiguous, empty and malformed SEARCH blocks
#   3. Ollama request options (context window, temperature, stream errors)
#   4. Lane 2 symbol inference from the request text

import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from context.context_package import ResolvedSymbol
from editing.ast_locator import ASTNodeInfo
from editing.patch_applier import PatchApplier
from editing.symbol_resolver import SymbolResolver, SymbolResolutionError
from execution.cursor_engine import symbol_from_goal
from inference.router import TaskType
from llm.ollama_client import OllamaClient


def _block(search, replace):
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE"


# ---------------------------------------------------------------- 1. resolver

class TestSymbolResolver(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="resolver_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        with open(os.path.join(self.root, "svc.py"), "w", encoding="utf-8") as f:
            f.write("def helper():\n    return 1\n\n\ndef target():\n    return 2\n")
        self.resolver = SymbolResolver(repo_root=self.root)

    def _db(self, rows):
        return patch.object(self.resolver._inner, "resolve", return_value=rows)

    def test_falls_back_to_ast_when_symbol_not_indexed(self):
        with self._db([]):
            handles = self.resolver.resolve("target", file_path="svc.py")
        self.assertEqual(len(handles), 1)
        self.assertEqual((handles[0].start_line, handles[0].end_line), (5, 6))

    def test_absolute_editor_path_also_falls_back(self):
        with self._db([]):
            handles = self.resolver.resolve("target", file_path=os.path.join(self.root, "svc.py"))
        self.assertEqual(handles[0].start_line, 5)

    def test_unknown_symbol_raises_instead_of_returning_nothing(self):
        with self._db([]):
            with self.assertRaises(SymbolResolutionError):
                self.resolver.resolve("does_not_exist", file_path="svc.py")

    def test_db_match_without_file_path_does_not_crash(self):
        row = ResolvedSymbol(name="f", file_path="a.py", symbol_type="function",
                             signature="", start_line=3, end_line=4)
        with self._db([row]):
            handles = self.resolver.resolve("f")
        self.assertEqual([(h.file_path, h.start_line) for h in handles], [("a.py", 3)])

    def test_db_results_filtered_by_absolute_editor_path(self):
        rows = [ResolvedSymbol(name="f", file_path="other.py", symbol_type="function",
                               signature="", start_line=1, end_line=2),
                ResolvedSymbol(name="f", file_path="svc.py", symbol_type="function",
                               signature="", start_line=7, end_line=8)]
        with self._db(rows):
            handles = self.resolver.resolve("f", file_path=os.path.join(self.root, "svc.py"))
        self.assertEqual([h.file_path for h in handles], ["svc.py"])


# ---------------------------------------------------------- 2. patch applier

class TestPatchApplier(unittest.TestCase):

    def setUp(self):
        self.applier = PatchApplier()

    def test_unique_match_is_applied(self):
        out = self.applier.apply("a = 1\nb = 2\n", _block("b = 2", "b = 3"))
        self.assertEqual(out, "a = 1\nb = 3\n")

    def test_ambiguous_match_is_rejected(self):
        src = "def a():\n    return None\n\ndef b():\n    return None\n"
        with self.assertRaisesRegex(ValueError, "matches 2 places"):
            self.applier.apply(src, _block("    return None", "    return 0"))

    def test_empty_search_does_not_prepend_to_file(self):
        with self.assertRaisesRegex(ValueError, "Empty SEARCH"):
            self.applier.apply("x = 1\n", _block("", "import os"))

    def test_malformed_block_is_an_error_not_a_silent_no_op(self):
        with self.assertRaisesRegex(ValueError, "Malformed"):
            self.applier.apply("x = 1\n", "<<<<<<< SEARCH\nx = 1\n>>>>>>> REPLACE")

    def test_replacement_may_contain_separator_line(self):
        out = self.applier.apply("TITLE\n", _block("TITLE", "TITLE\n======="))
        self.assertEqual(out, "TITLE\n=======\n")

    def test_full_replacement_fallback_keeps_trailing_newline(self):
        info = ASTNodeInfo(node_type="fallback", name="f", start_line=1, end_line=1,
                           start_byte=0, end_byte=0, content="not present")
        out = self.applier.apply("def f(): pass\nx = 1\n", "def f(): return 1", symbol_info=info)
        self.assertTrue(out.endswith("\n"))

    def test_span_patch_failure_never_pastes_conflict_markers(self):
        content = "def f():\n    return 1\n"
        info = ASTNodeInfo(node_type="function", name="f", start_line=1, end_line=2,
                           start_byte=0, end_byte=len(content.encode()), content=content)
        with self.assertRaises(ValueError):
            self.applier.apply_span_patch(content, _block("return 999", "return 2"), info)


# --------------------------------------------------------------- 3. LLM options

class TestOllamaOptions(unittest.TestCase):

    def setUp(self):
        self.client = OllamaClient()

    def test_edit_tasks_are_near_greedy(self):
        opts = self.client.build_options([{"role": "user", "content": "x"}], task_type=TaskType.EDIT_SMALL)
        self.assertLessEqual(opts["temperature"], 0.1)

    def test_context_window_grows_with_prompt(self):
        small = self.client.build_options([{"role": "user", "content": "x" * 100}])
        large = self.client.build_options([{"role": "user", "content": "x" * 40000}])
        self.assertEqual(small["num_ctx"], 4096)
        self.assertGreaterEqual(large["num_ctx"], 40000 // 3)

    def test_context_window_is_capped(self):
        opts = self.client.build_options([{"role": "user", "content": "x" * 10_000_000}])
        self.assertEqual(opts["num_ctx"], OllamaClient.MAX_NUM_CTX)

    def test_explicit_overrides_win(self):
        opts = self.client.build_options([], task_type=TaskType.CHAT, temperature=0.9, num_ctx=2048)
        self.assertEqual((opts["temperature"], opts["num_ctx"]), (0.9, 2048))

    def test_options_are_sent_to_ollama(self):
        resp = MagicMock()
        resp.json.return_value = {"message": {"content": "ok"}}
        with patch("llm.ollama_client.requests.post", return_value=resp) as post, \
             patch.object(self.client.router, "route", return_value="m"):
            self.client.chat([{"role": "user", "content": "hi"}], task_type=TaskType.EDIT_SMALL)
        sent = post.call_args.kwargs["json"]["options"]
        self.assertIn("num_ctx", sent)
        self.assertEqual(sent["temperature"], 0.1)

    def test_stream_error_chunk_raises(self):
        resp = MagicMock()
        resp.iter_lines.return_value = [b'{"message": {"content": "partial"}}',
                                        b'{"error": "model ran out of memory"}']
        with patch("llm.ollama_client.requests.post", return_value=resp):
            tokens = self.client.chat([{"role": "user", "content": "hi"}], stream=True)
            self.assertEqual(next(tokens), "partial")
            with self.assertRaisesRegex(RuntimeError, "out of memory"):
                next(tokens)


# ------------------------------------------------------- 4. symbol inference

class TestSymbolFromGoal(unittest.TestCase):

    def test_examples(self):
        cases = {
            "add logging to def add in math.py": "add",
            "add logging to the approveLeave method": "approveLeave",
            "rename method approveLeave to approve": "approveLeave",
            "fix null check in EmployeeService.updateUser": "EmployeeService.updateUser",
            "make `parse_args` accept a list": "parse_args",
            "optimize compute_total() please": "compute_total",
            "add null check in getUserById": "getUserById",
        }
        for goal, expected in cases.items():
            with self.subTest(goal=goal):
                self.assertEqual(symbol_from_goal(goal), expected)

    def test_file_names_are_not_symbols(self):
        self.assertIsNone(symbol_from_goal("update math.py to use floats"))
        self.assertIsNone(symbol_from_goal("refactor src/AuthService.java"))

    def test_no_wild_guess(self):
        self.assertIsNone(symbol_from_goal("add a docstring to the class that handles auth"))


if __name__ == "__main__":
    unittest.main()
