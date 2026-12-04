import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path


class OfficialContactStore:
    """Persist observed QQ Official contacts independently of conversations."""

    def __init__(self, path: Path):
        """Configure a lazy, incrementally updated contact database.

        Args:
            path: Database file in the plugin's persistent data directory.
        """
        self.path = Path(path)
        self._lock = asyncio.Lock()

    async def load(self) -> tuple[dict[str, dict], dict[str, dict[str, dict]]]:
        """Restore contacts and group memberships without blocking the loop.

        Returns:
            Session records and membership maps, both keyed by group/session UMO.

        Raises:
            sqlite3.Error: If the database cannot be opened or read.
            ValueError: If a stored record contains invalid JSON.
        """
        async with self._lock:
            return await asyncio.to_thread(self._execute)

    async def save(
        self,
        sessions: dict[str, dict],
        members: dict[str, dict[str, dict]] | None = None,
    ) -> None:
        """Atomically upsert the supplied contacts and memberships.

        Args:
            sessions: Session UMO to contact record; omitted records stay intact.
            members: Group UMO to member OpenID to record; only supplied members
                are updated, preserving every other member of the same group.

        Raises:
            sqlite3.Error: If the transaction cannot be committed.
            TypeError: If a record is not JSON serializable.
        """
        # Freeze records before the first await; callers may update their caches.
        session_rows = [
            (key, json.dumps(record, ensure_ascii=False))
            for key, record in sessions.items()
        ]
        member_rows = [
            (group_key, member_id, json.dumps(record, ensure_ascii=False))
            for group_key, group_members in (members or {}).items()
            for member_id, record in group_members.items()
        ]
        if not session_rows and not member_rows:
            return
        async with self._lock:
            await asyncio.to_thread(self._execute, session_rows, member_rows)

    def _execute(
        self,
        session_rows: list[tuple[str, str]] | None = None,
        member_rows: list[tuple[str, str, str]] | None = None,
    ) -> tuple[dict[str, dict], dict[str, dict[str, dict]]] | None:
        """Run one read or write with a connection owned by the worker thread.

        Args:
            session_rows: Serialized contacts; None selects a read operation.
            member_rows: Serialized memberships to save with the contacts.

        Returns:
            Restored contacts and memberships for reads, or None after a write.

        Raises:
            sqlite3.Error: If schema creation or database access fails.
            ValueError: If a stored record contains invalid JSON.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A Connection context commits/rolls back but does not close the handle.
        with closing(sqlite3.connect(self.path, timeout=30)) as connection:
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS sessions "
                    "(session_key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
                )
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS group_members "
                    "(group_key TEXT NOT NULL, member_id TEXT NOT NULL, "
                    "payload TEXT NOT NULL, PRIMARY KEY (group_key, member_id))"
                )
                if session_rows is not None:
                    connection.executemany(
                        "INSERT INTO sessions (session_key, payload) VALUES (?, ?) "
                        "ON CONFLICT(session_key) DO UPDATE SET payload=excluded.payload",
                        session_rows,
                    )
                    connection.executemany(
                        "INSERT INTO group_members (group_key, member_id, payload) "
                        "VALUES (?, ?, ?) ON CONFLICT(group_key, member_id) "
                        "DO UPDATE SET payload=excluded.payload",
                        member_rows or [],
                    )
                    return None

                sessions = {}
                for key, payload in connection.execute(
                    "SELECT session_key, payload FROM sessions"
                ):
                    record = json.loads(payload)
                    record["name_checked"] = False
                    sessions[key] = record
                members = {}
                for group_key, member_id, payload in connection.execute(
                    "SELECT group_key, member_id, payload FROM group_members"
                ):
                    members.setdefault(group_key, {})[member_id] = json.loads(payload)
                return sessions, members
