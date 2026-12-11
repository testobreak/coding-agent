# runtime/server.py
#
# Zero-dependency local agent API server running on localhost:8000.
# Handles CORS and JSON routing to integrate the backend runtime with the VS Code extension.
#
# Security model: the server binds to 127.0.0.1 only, but several endpoints
# write to disk, so it must also refuse requests driven by a web page the user
# happens to have open (CSRF) or by a hostile DNS name re-bound to 127.0.0.1.
# Editor clients (VS Code / JetBrains / Neovim) talk to it from a local process
# and send no browser Origin header, so we:
#   * reject any request whose Host header is not a loopback name,
#   * reject any request carrying an Origin that is not an editor webview,
#   * never emit a wildcard Access-Control-Allow-Origin.

import json
import os
import re
import sys
from http.server import ThreadingHTTPServer as HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Optional

# Setup path so we can import from agent modules
AGENT_ROOT = Path(__file__).resolve().parent.parent
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))
# repository_intelligence lives next to .agent; append (not prepend) so .agent modules win.
if str(AGENT_ROOT.parent) not in sys.path:
    sys.path.append(str(AGENT_ROOT.parent))

from runtime.runtime import Runtime
from runtime.editor.models import RuntimeContext, Diagnostic
from editing.symbol_handle import SymbolHandle
from editing.patch_applier import PatchApplier

# Upper bound on request bodies (unsaved buffers can be large, but not unbounded).
MAX_BODY_BYTES = 32 * 1024 * 1024

# Edits share the runtime's StateManager, the files on disk and the git stash, and
# the server is threaded: run at most one /modify edit pipeline at a time.
import threading
_EDIT_LOCK = threading.Lock()

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
# Origins an editor webview may legitimately send (VS Code / Cursor / Theia webviews).
_ALLOWED_ORIGIN_RE = re.compile(r"^(vscode-webview|vscode-file|cursor-webview|theia-webview)://", re.IGNORECASE)


def _repo_root() -> str:
    """Repository root the editor's relative paths are resolved against."""
    repo_root = os.getcwd()
    if os.path.basename(repo_root) == ".agent":
        repo_root = os.path.dirname(repo_root)
    return os.path.abspath(repo_root)


def _confine_to_repo(path: str) -> str:
    """Resolve `path` (relative or absolute) and refuse anything outside the repo root."""
    root = os.path.realpath(_repo_root())
    full = os.path.realpath(os.path.join(root, path))
    if os.path.normcase(os.path.commonpath([root, full])) != os.path.normcase(root):
        raise ValueError(f"Path outside repository: {path}")
    return full


def _offset_to_line_col(content: str, offset: int):
    """Convert a 0-based character offset into a (1-based line, 0-based column) pair."""
    offset = max(0, min(int(offset), len(content)))
    line = content.count("\n", 0, offset) + 1
    col = offset - (content.rfind("\n", 0, offset) + 1)
    return line, col


class AgentHTTPHandler(BaseHTTPRequestHandler):
    _runtime = None
    _latest_editor_state = {}

    @classmethod
    def get_runtime(cls):
        if cls._runtime is None:
            cls._runtime = Runtime()
        return cls._runtime

    # ------------------------------------------------------------------
    # Request guards / headers
    # ------------------------------------------------------------------
    def _allowed_origin(self) -> Optional[str]:
        origin = self.headers.get("Origin")
        if origin and _ALLOWED_ORIGIN_RE.match(origin):
            return origin
        return None

    def _check_request_source(self) -> bool:
        """Reject DNS-rebinding (bad Host) and browser-page (foreign Origin) requests."""
        host = (self.headers.get("Host") or "").strip().lower()
        hostname = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
        if hostname not in _LOOPBACK_HOSTS:
            self._send_json(403, {"error": "Forbidden host"})
            return False
        origin = self.headers.get("Origin")
        if origin and not self._allowed_origin():
            self._send_json(403, {"error": "Forbidden origin"})
            return False
        return True

    def _send_cors_headers(self):
        origin = self._allowed_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _set_headers(self, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_cors_headers()
        self.end_headers()

    def _send_json(self, status, obj):
        self._set_headers(status)
        self.wfile.write(json.dumps(obj).encode('utf-8'))

    def _set_sse_headers(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        # The stream has no Content-Length, so its end is signalled by closing the
        # socket. "keep-alive" here made http.server hold the connection open after
        # the handler returned, hanging clients that read until EOF.
        self.send_header("Connection", "close")
        self._send_cors_headers()
        self.end_headers()
        self.close_connection = True

    def do_OPTIONS(self):
        if not self._check_request_source():
            return
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._check_request_source():
            return
        if self.path == "/editor/state":
            self._send_json(200, AgentHTTPHandler._latest_editor_state)
        else:
            self._send_json(404, {"error": "Endpoint not found"})

    def do_POST(self):
        if not self._check_request_source():
            return

        try:
            content_length = int(self.headers.get('Content-Length', 0))
        except ValueError:
            content_length = -1
        if content_length < 0 or content_length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send_json(413 if content_length > MAX_BODY_BYTES else 400,
                            {"error": "Invalid or oversized Content-Length"})
            return

        try:
            post_data = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(post_data) if post_data else {}
            if not isinstance(payload, dict):
                raise ValueError("payload must be a JSON object")
        except Exception as e:
            self._send_json(400, {"error": f"Invalid JSON payload: {e}"})
            return

        if self.path == "/chat":
            self.handle_chat(payload)
        elif self.path == "/retrieve":
            self.handle_retrieve(payload)
        elif self.path == "/modify":
            self.handle_modify(payload)
        elif self.path == "/apply_patch":
            self.handle_apply_patch(payload)
        elif self.path == "/preview_patch":
            self.handle_preview_patch(payload)
        elif self.path == "/diagnostics":
            self.handle_diagnostics(payload)
        elif self.path == "/editor/state":
            AgentHTTPHandler._latest_editor_state = payload
            self._set_headers(200)
            self.wfile.write(json.dumps({"status": "ok"}).encode('utf-8'))
        elif self.path == "/editor/apply_patches":
            self.handle_apply_patches(payload)
        else:
            self._set_headers(404)
            self.wfile.write(json.dumps({"error": "Endpoint not found"}).encode('utf-8'))

    def handle_chat(self, payload):
        query = payload.get("query")
        if not query:
            self._set_headers(400)
            self.wfile.write(json.dumps({"error": "Missing 'query' field"}).encode('utf-8'))
            return

        runtime = self.get_runtime()
        editor_context_json = payload.get("editor_context", {})
        
        # Map editor context
        runtime_ctx = self._map_editor_context(editor_context_json)
        
        self._set_sse_headers()

        def on_progress(event_type, content):
            data = json.dumps({"type": event_type, "content": content})
            try:
                self.wfile.write(f"data: {data}\n\n".encode('utf-8'))
                self.wfile.flush()
            except Exception:
                pass

        # Route query using Intent Router
        from runtime.fast_path_router import FastPathRouter
        from routing.intent_router import ExecutionMode
        
        route_decision = FastPathRouter.route(query, runtime_ctx)
        mode = route_decision.execution_mode

        try:
            if mode == ExecutionMode.INLINE:
                from execution.inline_executor import InlineExecutor
                engine = InlineExecutor(runtime)
                res = engine.run(query, runtime_ctx, on_progress=on_progress)
                on_progress("done", {"status": "success", "response": res})
                
            elif mode in (ExecutionMode.ASSIST, ExecutionMode.ANALYZE):
                from execution.assist_executor import AssistExecutor
                engine = AssistExecutor(runtime)
                res = engine.run(query, runtime_ctx, on_progress=on_progress)
                on_progress("done", {"status": "success", "response": res})
                
            elif mode == ExecutionMode.PATCH:
                from execution.patch_executor import PatchExecutor
                handler = PatchExecutor(runtime)
                res = handler.run(query, runtime_ctx, on_progress=on_progress)
                on_progress("done", {
                    "status": "success" if res.get("success") else "failed",
                    "patch": res.get("patch"),
                    "file_path": res.get("file_path")
                })
                
            else: # ExecutionMode.AGENT
                raise RuntimeError("Agent mode is not supported by Local Cursor's pure Cursor runtime.")
        except Exception as e:
            try:
                import traceback
                traceback.print_exc()
                data = json.dumps({"type": "error", "content": f"Execution failed: {e}"})
                self.wfile.write(f"data: {data}\n\n".encode('utf-8'))
                self.wfile.flush()
            except Exception:
                pass

    def handle_retrieve(self, payload):
        query = payload.get("query")
        if not query:
            self._set_headers(400)
            self.wfile.write(json.dumps({"error": "Missing 'query' field"}).encode('utf-8'))
            return

        runtime = self.get_runtime()
        editor_context_json = payload.get("editor_context", {})
        runtime_ctx = self._map_editor_context(editor_context_json)

        try:
            from runtime.fast_path_router import FastPathRouter
            from context.context_builder import ContextBuilder
            
            route_decision = FastPathRouter.route(query, runtime_ctx)
            mode = route_decision.execution_mode
            
            # Build mock state to hold runtime context
            class MockState:
                def __init__(self, rc):
                    self.runtime_context = rc
                    self.session_id = "default"
                    self.open_files = []
            
            state = MockState(runtime_ctx)
            builder = ContextBuilder(runtime.executor.retrieval_pipeline, runtime.state_manager)
            pkg = builder.build_planning_context(query, state=state, mode=mode.value)
            
            # Serialize planning context
            response_data = {
                "goal": pkg.goal,
                "primary_symbol": self._serialize_symbol(pkg.primary_symbol),
                "callers": [self._serialize_symbol(c) for c in pkg.callers],
                "callees": [self._serialize_symbol(c) for c in pkg.callees],
                "related_tests": [self._serialize_symbol(t) for t in pkg.related_tests],
                "imports": pkg.imports,
                "snippets": [
                    {
                        "symbol": s.symbol,
                        "source": s.source,
                        "relevance": s.relevance
                    }
                    for s in pkg.snippets
                ]
            }
            self._set_headers(200)
            self.wfile.write(json.dumps(response_data).encode('utf-8'))
        except Exception as e:
            self._set_headers(500)
            self.wfile.write(json.dumps({"error": f"Retrieval failed: {e}"}).encode('utf-8'))

    def handle_modify(self, payload):
        query = payload.get("query")
        if not query:
            self._send_json(400, {"error": "Missing 'query' field"})
            return
        editor_context_json = payload.get("editor_context", {})
        
        runtime = self.get_runtime()
        runtime_ctx = self._map_editor_context(editor_context_json)

        self._set_sse_headers()

        def on_progress(event_type, content):
            data = json.dumps({"type": event_type, "content": content})
            try:
                self.wfile.write(f"data: {data}\n\n".encode('utf-8'))
                self.wfile.flush()
            except Exception:
                pass

        try:
            task_id = str(os.urandom(16).hex())
            if not _EDIT_LOCK.acquire(blocking=False):
                on_progress("status", "Waiting for the previous edit to finish...")
                _EDIT_LOCK.acquire()
            try:
                # Run the edit pipeline in preview mode: the files on disk are left
                # untouched and the proposal is returned for review in the editor.
                result = runtime.run_goal(
                    query,
                    on_progress=on_progress,
                    editor_context=runtime_ctx,
                    preview=True,
                    force_edit=True,
                )
            finally:
                _EDIT_LOCK.release()

            if isinstance(result, dict):
                response_data = dict(result)
            else:  # defensive: a non-edit path returned plain text
                response_data = {"status": "failed", "message": str(result), "proposals": [],
                                 "file_path": None, "patch": None}
            response_data["task_id"] = task_id

            if response_data["status"] == "failed":
                on_progress("error", f"Modification failed: {response_data.get('message')}")
            else:
                on_progress("done", response_data)
        except Exception as e:
            try:
                data = json.dumps({"type": "error", "content": f"Modification failed: {e}"})
                self.wfile.write(f"data: {data}\n\n".encode('utf-8'))
                self.wfile.flush()
            except Exception:
                pass

    def handle_apply_patch(self, payload):
        file_path = payload.get("file_path")
        patch = payload.get("patch")
        if not file_path or not patch:
            self._set_headers(400)
            self.wfile.write(json.dumps({"error": "Missing 'file_path' or 'patch' field"}).encode('utf-8'))
            return

        try:
            runtime = self.get_runtime()
            applier = PatchApplier()
            content = runtime.file_manager.read_file(file_path)
                
            try:
                new_content = applier.apply(content, patch)
                runtime.file_manager.write_file(file_path, new_content)
                self._set_headers(200)
                self.wfile.write(json.dumps({"status": "applied"}).encode('utf-8'))
            except ValueError as ve:
                self._set_headers(422)
                self.wfile.write(json.dumps({"error": str(ve)}).encode('utf-8'))
        except Exception as e:
            self._set_headers(500)
            import traceback
            traceback.print_exc()
            self.wfile.write(json.dumps({"error": f"Patch application error: {e}"}).encode('utf-8'))

    def handle_preview_patch(self, payload):
        """Apply a patch to caller-supplied content and return the result; never touches disk."""
        content = payload.get("content")
        patch = payload.get("patch")
        if not isinstance(content, str) or not patch:
            self._send_json(400, {"error": "Missing 'content' or 'patch' field"})
            return
        try:
            new_content = PatchApplier().apply(content, patch)
            self._send_json(200, {"status": "previewed", "content": new_content})
        except ValueError as ve:
            self._send_json(422, {"error": str(ve)})
        except Exception as e:
            self._send_json(500, {"error": f"Patch preview error: {e}"})

    def handle_diagnostics(self, payload):
        # Simply cache diagnostics
        diagnostics_json = payload.get("diagnostics", [])
        from context.session_cache import SessionCache
        session_ctx = SessionCache.get_session("default")
        
        session_ctx.diagnostics = []
        for d in diagnostics_json:
            session_ctx.diagnostics.append(Diagnostic(
                file=d.get("file", ""),
                line=d.get("line", 0),
                severity=d.get("severity", "error"),
                message=d.get("message", ""),
                source=d.get("source", "")
            ))
        
        self._set_headers(200)
        self.wfile.write(json.dumps({"status": "registered", "count": len(session_ctx.diagnostics)}).encode('utf-8'))

    # Helper methods
    def _map_editor_context(self, ctx_json) -> RuntimeContext:
        if not ctx_json:
            return RuntimeContext()
            
        diagnostics = []
        for d in ctx_json.get("diagnostics", []):
            diagnostics.append(Diagnostic(
                file=d.get("file", ""),
                line=d.get("line", 0),
                severity=d.get("severity", ""),
                message=d.get("message", ""),
                source=d.get("source", "")
            ))
            
        cursor_pos = None
        cursor_offset = ctx_json.get("cursor_position")
        active_file = ctx_json.get("active_file")
        
        if "cursor_line" in ctx_json:
            cursor_pos = (ctx_json["cursor_line"], ctx_json.get("cursor_column", 0))
        elif cursor_offset is not None and active_file:
            try:
                content = ctx_json.get("unsaved_buffer")
                if content is None:
                    full_path = _confine_to_repo(active_file)
                    if os.path.exists(full_path):
                        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                            content = f.read()

                if content is not None:
                    # splitlines() drops a trailing empty line, which put a cursor sitting
                    # right after a newline on the previous line; count newlines instead.
                    cursor_pos = _offset_to_line_col(content, cursor_offset)
            except Exception:
                pass
            
        sel_range = None
        if "selection_range" in ctx_json:
            r = ctx_json["selection_range"]
            try:
                sel_range = ((r[0][0], r[0][1]), (r[1][0], r[1][1]))
            except Exception:
                pass

        # Build client-specific IDEContext via IDEBridge adapter
        from ide.bridge import IDEBridge
        client_name = ctx_json.get("client") or ""
        adapter = IDEBridge.get_adapter(client_name)
        ide_ctx = adapter.parse_payload(ctx_json)

        # Update VirtualWorkspace if unsaved buffer is provided
        if active_file:
            full_path = os.path.abspath(os.path.join(_repo_root(), active_file))

            unsaved = ctx_json.get("unsaved_buffer")
            if unsaved is not None:
                from ide.virtual_workspace import VirtualWorkspace
                VirtualWorkspace.get_instance().set_buffer(full_path, unsaved)

        return RuntimeContext(
            active_file=active_file,
            cursor_position=cursor_pos,
            selection=ctx_json.get("selection") or ctx_json.get("selected_text"),
            selection_range=sel_range,
            open_tabs=ctx_json.get("open_tabs", []),
            diagnostics=diagnostics,
            visible_range=ctx_json.get("visible_range"),
            unsaved_buffer=ctx_json.get("unsaved_buffer"),
            ide_context=ide_ctx
        )

    def handle_apply_patches(self, payload):
        patches = payload.get("patches", [])
        if not patches:
            self._set_headers(400)
            self.wfile.write(json.dumps({"error": "Missing 'patches' list"}).encode('utf-8'))
            return

        from collections import defaultdict

        # 1. Validate every edit and confine every path before touching disk.
        file_edits = defaultdict(list)
        try:
            if not isinstance(patches, list):
                raise ValueError("'patches' must be a list")
            for p in patches:
                if not isinstance(p, dict):
                    raise ValueError("each patch must be an object")
                start_line, end_line = int(p["start_line"]), int(p["end_line"])
                replacement = p["replacement"]
                if not isinstance(replacement, str):
                    raise ValueError("'replacement' must be a string")
                if start_line < 1 or end_line < start_line - 1:
                    raise ValueError(f"invalid line range {start_line}-{end_line}")
                full_path = _confine_to_repo(p["file_path"])
                file_edits[full_path].append((start_line, end_line, replacement))
        except (KeyError, TypeError, ValueError) as e:
            self._send_json(400, {"error": f"Invalid patch: {e}"})
            return

        # 2. Compute every new file body in memory so a bad file aborts the whole batch.
        new_contents = {}
        try:
            for full_path, edits in file_edits.items():
                if not os.path.isfile(full_path):
                    raise FileNotFoundError(f"File not found: {full_path}")
                with open(full_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                    original = f.read()
                newline = "\r\n" if "\r\n" in original else "\n"
                had_trailing_newline = original.endswith(("\n", "\r"))
                content_lines = original.splitlines()

                # Apply bottom-up so earlier line numbers stay valid; reject overlaps,
                # which would otherwise silently clobber each other.
                edits.sort(key=lambda e: e[0], reverse=True)
                prev_start = None
                for start_line, end_line, replacement in edits:
                    if prev_start is not None and end_line >= prev_start:
                        raise ValueError(f"Overlapping edits in {full_path} at line {start_line}")
                    if start_line - 1 > len(content_lines):
                        raise ValueError(f"Edit at line {start_line} is past end of {full_path}")
                    content_lines[start_line - 1:end_line] = replacement.splitlines()
                    prev_start = start_line

                body = newline.join(content_lines)
                if had_trailing_newline or not original:
                    body += newline
                new_contents[full_path] = body
        except FileNotFoundError as e:
            self._send_json(404, {"error": str(e)})
            return
        except ValueError as e:
            self._send_json(422, {"error": str(e)})
            return

        # 3. Write.
        try:
            for full_path, body in new_contents.items():
                with open(full_path, "w", encoding="utf-8", newline="") as f:
                    f.write(body)
            self._send_json(200, {"status": "applied", "count": len(patches)})
        except Exception as e:
            self._send_json(500, {"error": f"Failed to apply patches: {e}"})

    def _serialize_symbol(self, handle: Optional[SymbolHandle]):
        if not handle:
            return None
        return {
            "symbol_id": handle.symbol_id,
            "fqn": handle.fqn,
            "kind": handle.kind,
            "file_path": handle.file_path,
            "start_line": handle.start_line,
            "end_line": handle.end_line
        }

def run_server(port=8000):
    import socket
    # Pre-flight availability check
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(('127.0.0.1', port))
    except OSError:
        print(f"[CursorServer] Error: Port {port} is already in use by another process.")
        print(f"[CursorServer] Please check running processes (e.g. run: lsof -i :{port}) and terminate any existing instances.")
        sys.exit(1)
    finally:
        sock.close()

    server_address = ('127.0.0.1', port)
    httpd = HTTPServer(server_address, AgentHTTPHandler)
    print(f"[CursorServer] Server running on port {port}...")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("[CursorServer] Stopping server...")
        httpd.server_close()

if __name__ == "__main__":
    from core.console import ensure_utf8_stdio
    ensure_utf8_stdio()
    port = 8000
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    run_server(port)
