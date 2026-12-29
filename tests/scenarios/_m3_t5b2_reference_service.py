"""Independent HTTP request log and committed effects for the reference business service."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from uuid import uuid4

from scripts.m3_t5b2.reconciliation import Action


class ReferenceService:
    """Commit every valid request without application-level deduplication."""

    def __init__(self, path: Path, action: Action) -> None:
        self._path = path
        self._action = action
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE requests (event TEXT PRIMARY KEY, dispatch TEXT NOT NULL)")
            db.execute("CREATE TABLE effects (event TEXT PRIMARY KEY, request TEXT NOT NULL REFERENCES requests)")
        self.invalid_requests = 0

    async def serve(self) -> asyncio.Server:
        """Bind an ephemeral socket on loopback."""
        return await asyncio.start_server(self._write, "127.0.0.1", 0)

    def _commit(self, dispatch: str) -> None:
        request_id = uuid4().hex
        with sqlite3.connect(self._path) as db:
            db.execute("INSERT INTO requests VALUES (?, ?)", (request_id, dispatch))
        with sqlite3.connect(self._path) as db:
            db.execute("INSERT INTO effects VALUES (?, ?)", (uuid4().hex, request_id))

    async def _write(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            request, *headers = data.decode("ascii").split("\r\n")
            fields = dict(line.lower().split(": ", 1) for line in headers if ": " in line)
            dispatch = fields.get("x-reference-dispatch")
            if request != f"POST /{self._action.correlation} HTTP/1.1" or not dispatch:
                self.invalid_requests += 1
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return
            await asyncio.to_thread(self._commit, dispatch)
        finally:
            # Intentionally close before writing any HTTP response.
            writer.close()
            await writer.wait_closed()

    def snapshot(self) -> tuple[tuple[tuple[Action, str], ...], tuple[tuple[Action, str], ...], set[str]]:
        """Read independently committed request and business effect identifiers."""
        with sqlite3.connect(self._path) as db:
            requests = db.execute("SELECT event, dispatch FROM requests").fetchall()
            effects = db.execute("SELECT event FROM effects").fetchall()
        return (
            tuple((self._action, event) for event, _ in requests),
            tuple((self._action, event) for (event,) in effects),
            {dispatch for _, dispatch in requests},
        )
