# repository/file_manager.py

from pathlib import Path
import shutil
import threading
from dataclasses import dataclass
from typing import Dict, Optional


_NO_OVERLAY = object()


@dataclass
class JournalEntry:
    """Pre-write state of one file, captured the first time it is written."""
    path: Path
    original_bytes: Optional[bytes]     # None => the file did not exist
    original_overlay: object = _NO_OVERLAY  # unsaved editor buffer, if any


class FileManager:

    IGNORE_DIRS = {
        ".git",
        "__pycache__",
        "node_modules",
        ".agent",
        "tmp",
        "target",
        "build",
        "dist",
        "out",
        "bin",
        "obj",
        ".gradle",
        ".mvn",
        ".idea",
        ".vscode",
        "classes",
        "generated"
    }

    def __init__(
        self,
        root="."
    ):

        self.root = Path(
            root
        ).resolve()
        self._cached_files = {}

    # =====================================================
    # PATH RESOLUTION
    # =====================================================

    def resolve_path(
        self,
        path
    ):

        target = (
            self.root / path
        ).resolve()

        #
        # CRITICAL SECURITY FIX
        #
        # Prevent escaping repository root:
        #
        # ../../secret.txt
        #
        try:

            target.relative_to(
                self.root
            )

        except ValueError:

            raise ValueError(
                "Path outside repository"
            )

        for part in target.parts:

            if part in self.IGNORE_DIRS:

                raise ValueError(
                    f"Ignored path: {path}"
                )

        return target

    # =====================================================
    # READ
    # =====================================================

    def read_file(
        self,
        path,
        start=None,
        end=None
    ):

        target = self.resolve_path(
            path
        )

        # Try reading from VirtualWorkspace overlay filesystem
        content = None
        try:
            from ide.virtual_workspace import VirtualWorkspace
            workspace = VirtualWorkspace.get_instance()
            abs_str = str(target.resolve())
            if workspace.exists(abs_str):
                content = workspace.read_file(abs_str)
        except Exception:
            pass

        if content is None:
            if not target.exists():
                raise FileNotFoundError(
                    path
                )

            content = target.read_text(
                encoding="utf-8",
                errors="ignore"
            )

        lines = content.splitlines()

        if (
            start is not None
            and end is not None
        ):

            sliced = lines[
                start:end
            ]

            return "\n".join(
                sliced
            )

        return content

    # =====================================================
    # WRITE
    # =====================================================

    # =====================================================
    # WRITE JOURNAL (per thread)
    # =====================================================
    #
    # While a journal is active on the current thread, every write_file call
    # records the file's original bytes (and unsaved-editor overlay) before its
    # first write. Callers can then inspect what an edit pipeline changed and
    # restore the originals, e.g. to turn a direct edit into a reviewable
    # proposal. Thread-local so concurrent requests never share a journal.

    _journal_local = threading.local()

    def start_write_journal(self) -> None:
        self._journal_local.entries = {}

    def stop_write_journal(self) -> Dict[str, JournalEntry]:
        entries = getattr(self._journal_local, "entries", None) or {}
        self._journal_local.entries = None
        return entries

    def _journal_record(self, target: Path) -> None:
        entries = getattr(self._journal_local, "entries", None)
        if entries is None or str(target) in entries:
            return
        original = target.read_bytes() if target.exists() else None
        overlay = _NO_OVERLAY
        try:
            from ide.virtual_workspace import VirtualWorkspace
            buffers = VirtualWorkspace.get_instance().buffer_overrides
            import os
            key = os.path.abspath(str(target))
            if key in buffers:
                overlay = buffers[key]
        except Exception:
            pass
        entries[str(target)] = JournalEntry(target, original, overlay)

    def restore_journal(self, entries: Dict[str, JournalEntry]) -> None:
        """Put every journaled file (and editor overlay) back exactly as it was."""
        self._cached_files.clear()
        for entry in entries.values():
            if entry.original_bytes is None:
                if entry.path.exists():
                    entry.path.unlink()
            else:
                entry.path.write_bytes(entry.original_bytes)
            try:
                from ide.virtual_workspace import VirtualWorkspace
                ws = VirtualWorkspace.get_instance()
                if entry.original_overlay is _NO_OVERLAY:
                    ws.clear_buffer(str(entry.path))
                else:
                    ws.set_buffer(str(entry.path), entry.original_overlay)
            except Exception:
                pass

    def write_file(
        self,
        path,
        content,
        backup=True
    ):

        self._cached_files.clear()

        target = self.resolve_path(
            path
        )

        self._journal_record(target)

        target.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        # Preserve the file's existing line-ending style. read_file() hands out
        # "\n"-normalized text, and text-mode writes on Windows would otherwise
        # turn every LF file into CRLF (a whole-file diff on each agent edit).
        newline = "\n"
        if target.exists():
            if b"\r\n" in target.read_bytes():
                newline = "\r\n"

        if (
            backup
            and target.exists()
        ):
            backup_dir = self.root / ".agent" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / f"{target.name}.bak"

            shutil.copy2(
                target,
                backup_path
            )

        text = content.replace("\r\n", "\n")
        if newline != "\n":
            text = text.replace("\n", newline)
        with open(target, "w", encoding="utf-8", newline="") as f:
            f.write(text)

        # Keep an unsaved-editor overlay in sync, otherwise read_file() would keep
        # returning the stale buffer instead of what was just written.
        try:
            from ide.virtual_workspace import VirtualWorkspace
            ws = VirtualWorkspace.get_instance()
            import os
            if os.path.abspath(str(target)) in ws.buffer_overrides:
                ws.set_buffer(str(target), content.replace("\r\n", "\n"))
        except Exception:
            pass

        try:
            rel = str(target.relative_to(self.root))
            from repository_intelligence.manifest.manifest_store import ManifestStore
            ManifestStore.update_file(str(self.root), rel)
        except Exception as e:
            print(f"[FileManager] Manifest update failed for {path}: {e}")

    # =====================================================
    # TEMP WRITE
    # =====================================================

    def temp_write(
        self,
        path,
        content
    ):

        temp_dir = (
            self.root
            / ".agent"
            / "tmp"
        )

        temp_dir.mkdir(
            parents=True,
            exist_ok=True
        )

        temp_path = (
            temp_dir / path
        ).resolve()

        #
        # SECURITY FIX
        # Prevent escaping temp folder
        #
        try:

            temp_path.relative_to(
                temp_dir.resolve()
            )

        except ValueError:

            raise ValueError(
                "Path outside temp directory"
            )

        temp_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        temp_path.write_text(
            content,
            encoding="utf-8"
        )

    # =====================================================
    # LIST FILES
    # =====================================================

    def list_files(
        self,
        root="."
    ):

        base = self.resolve_path(
            root
        )

        cache_key = str(base.resolve())
        if cache_key in self._cached_files:
            return self._cached_files[cache_key]

        files = []

        if not base.exists():
            return []

        import os
        for dirpath, dirnames, filenames in os.walk(str(base), topdown=True):
            # Prune ignored directories in place so os.walk doesn't traverse them
            dirnames[:] = [
                d for d in dirnames
                if d not in self.IGNORE_DIRS and not d.startswith(".")
            ]

            for filename in filenames:
                file = Path(dirpath) / filename
                if any(ignored in file.parts for ignored in self.IGNORE_DIRS):
                    continue
                files.append(
                    str(
                        file.relative_to(
                            self.root
                        )
                    )
                )

        self._cached_files[cache_key] = files
        return files

    # =====================================================
    # SEARCH
    # =====================================================

    def search_code(
        self,
        keyword
    ):

        matches = []

        keyword = str(
            keyword
        ).lower()

        for file in self.list_files():

            try:

                content = self.read_file(
                    file
                )

                if keyword in content.lower():

                    matches.append(
                        file
                    )

            except Exception:

                pass

        return matches
