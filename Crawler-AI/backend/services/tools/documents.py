"""``documents.find``: look up the owner's files in ~/Documents, ~/Downloads and
~/Desktop by name, and the one check every attachment from there passes
(``resolve``).

Why it exists: "Ask me about every text" (services.imessage.autopilot) turns a
friend's "send me your resume" into an email card with the file attached. The
model finds the file by name here; it never reads a file's contents, and the
only way a file leaves the Mac is gmail's send_email, behind its approval card,
which runs ``resolve`` again on the path the card shows.

Read-only and narrow: names, sizes and dates under those three folders,
hidden files and folders skipped, symlinks never followed, a bounded walk.
``resolve`` takes only a "~/<folder>/..." path that is a real file inside that
real folder (no link may lead out) and not hidden, at most
``MAX_ATTACH_BYTES``.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

FOLDERS = ("Documents", "Downloads", "Desktop")
MAX_QUERY_CHARS = 100
MAX_RESULTS = 20
# ponytail: a bounded os.walk; Spotlight (mdfind) if Documents outgrows it.
MAX_SCAN = 20000
MAX_ATTACH_BYTES = 15 * 1024 * 1024


def home() -> Path:
    return Path.home()


def _hidden(name: str) -> bool:
    return name.startswith(".")


def find(query: str) -> list[dict[str, Any]]:
    """Files in the owner's folders whose name holds every word of *query*,
    newest first."""
    words = [w for w in query.lower().split() if w]
    found: list[tuple[float, dict[str, Any]]] = []
    seen = 0
    for name in FOLDERS:
        top = home() / name
        if seen > MAX_SCAN or not top.is_dir():
            continue
        seen = _walk(top, f"~/{name}/", words, found, seen)
    found.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in found[:MAX_RESULTS]]


def _walk(
    top: Path, prefix: str, words: list[str], found: list[tuple[float, dict[str, Any]]], seen: int
) -> int:
    for folder, dirs, files in os.walk(top, followlinks=False):
        dirs[:] = [d for d in dirs if not _hidden(d)]
        for name in files:
            seen += 1
            if seen > MAX_SCAN:
                break
            if _hidden(name) or not all(w in name.lower() for w in words):
                continue
            full = Path(folder) / name
            try:
                info = full.lstat()
            except OSError:
                continue
            if not full.is_file() or full.is_symlink():
                continue
            found.append(
                (
                    info.st_mtime,
                    {
                        "name": name,
                        "path": prefix + str(full.relative_to(top)),
                        "size_kb": max(1, round(info.st_size / 1024)),
                        "modified": datetime.fromtimestamp(info.st_mtime, timezone.utc)
                        .date()
                        .isoformat(),
                    },
                )
            )
        if seen > MAX_SCAN:
            break
    return seen


def resolve(path: Any) -> tuple[Optional[Path], Optional[str]]:
    """The real file a "~/Documents/..." (or Downloads, Desktop) *path*
    names, or why it may not be attached."""
    folder = next(
        (f for f in FOLDERS if isinstance(path, str) and path.startswith(f"~/{f}/")), None
    )
    if folder is None:
        return None, (
            "Attach a file from your Documents, Downloads or Desktop folder "
            "(a path from documents.find)."
        )
    rel = str(path)[len(folder) + 3 :]
    if not rel or any(_hidden(part) or part == ".." for part in Path(rel).parts):
        return None, "That file can't be attached."
    top = (home() / folder).resolve()
    try:
        real = (top / rel).resolve(strict=True)
    except (OSError, RuntimeError):
        return None, f"That file isn't in your {folder} folder any more."
    if top not in real.parents or not real.is_file():
        return None, "That file can't be attached."
    if real.stat().st_size > MAX_ATTACH_BYTES:
        return None, "That file is too big to email (15 MB at most)."
    return real, None


class DocumentsToolkit:
    async def execute(self, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action != "find":
            return {"ok": False, "error": f"Unknown action documents.{action}."}
        query = params.get("query")
        if not isinstance(query, str) or not query.strip():
            return {"ok": False, "error": "Say what the file is called, like 'resume'."}
        if len(query) > MAX_QUERY_CHARS:
            return {"ok": False, "error": f"Keep the search under {MAX_QUERY_CHARS} characters."}
        if not any((home() / f).is_dir() for f in FOLDERS):
            return {"ok": False, "error": "There is no Documents, Downloads or Desktop folder here."}
        try:
            files = await asyncio.to_thread(find, query)
        except OSError:
            return {
                "ok": False,
                "error": "Crawler can't read your folders: it needs Full Disk Access.",
            }
        return {"ok": True, "files": files, "count": len(files)}
