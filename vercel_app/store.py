"""Durable session state and object storage with local development fallbacks."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .auth import database_provider, database_url

try:
    from vercel.blob.sync import put_blob
except ImportError:  # vercel < 0.12
    from vercel.blob import put as put_blob

try:
    from vercel.blob import list_objects
except ImportError:  # pragma: no cover
    list_objects = None


class StoreError(RuntimeError):
    pass


class SessionNotFound(StoreError):
    pass


class SessionConflict(StoreError):
    pass


_schema_ready: set[str] = set()
_schema_lock = threading.Lock()
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_BLOB_URL_PREFIX = "/local-blobs/"


class _SQLiteConnection(sqlite3.Connection):
    """Commit or roll back like sqlite3.Connection, then release the file handle."""

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def _configured(name: str) -> str:
    return os.getenv(name, "").strip()


def _local_data_root() -> Path:
    configured = _configured("LOCAL_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    if _configured("VERCEL"):
        return Path("/tmp/lingjie-image3d")
    return _PROJECT_ROOT / "var"


def local_blob_root() -> Path:
    return _local_data_root() / "blobs"


def local_blob_path(url_or_path: str) -> Path | None:
    """Resolve a local blob URL without allowing traversal outside the blob root."""
    if not url_or_path.startswith(LOCAL_BLOB_URL_PREFIX):
        return None
    relative = PurePosixPath(url_or_path[len(LOCAL_BLOB_URL_PREFIX):])
    if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        return None
    root = local_blob_root().resolve()
    candidate = root.joinpath(*relative.parts).resolve()
    if candidate == root or root not in candidate.parents:
        return None
    return candidate


def storage_status() -> dict[str, str]:
    return {
        "database": database_provider(),
        "blob": "vercel-blob" if _configured("BLOB_READ_WRITE_TOKEN") else "local-filesystem",
    }


def local_library_available() -> bool:
    """Return whether this process owns a durable, single-user local library."""
    return not database_url() and not _configured("VERCEL")


def _connect_postgres():
    connection = psycopg.connect(
        database_url(), row_factory=dict_row, connect_timeout=30,
        prepare_threshold=None,
    )
    _ensure_postgres_schema(connection)
    return connection


def _ensure_postgres_schema(connection) -> None:
    key = "postgresql"
    if key in _schema_ready:
        return
    with _schema_lock:
        if key in _schema_ready:
            return
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS image3d_sessions (
                id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL,
                state JSONB NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS deliverables (
                id TEXT PRIMARY KEY,
                task TEXT NOT NULL,
                name TEXT NOT NULL,
                pathname TEXT NOT NULL,
                url TEXT NOT NULL,
                size_bytes BIGINT NOT NULL DEFAULT 0,
                content_type TEXT,
                uploader_id TEXT,
                uploader_name TEXT,
                uploader_username TEXT,
                created_at DOUBLE PRECISION NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS background_removals (
                id TEXT PRIMARY KEY,
                original_name TEXT NOT NULL,
                png_data BYTEA NOT NULL,
                size_bytes BIGINT NOT NULL DEFAULT 0,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                uploader_id TEXT NOT NULL,
                uploader_name TEXT,
                uploader_username TEXT,
                created_at DOUBLE PRECISION NOT NULL
            )
            """
        )
        connection.execute(
            """CREATE INDEX IF NOT EXISTS background_removals_owner_created_idx
               ON background_removals (uploader_id, created_at DESC)"""
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS image3d_view_folders (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                views JSONB NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS image3d_color_drafts (
                id TEXT PRIMARY KEY,
                folder_id TEXT NOT NULL,
                data JSONB NOT NULL,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS image3d_color_schemes (
                id TEXT PRIMARY KEY,
                folder_id TEXT NOT NULL,
                name TEXT NOT NULL,
                views JSONB NOT NULL,
                analysis JSONB NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )
            """
        )
        connection.commit()
        _schema_ready.add(key)


def _connect_sqlite() -> sqlite3.Connection:
    database_path = _local_data_root() / "image3d.sqlite3"
    try:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(database_path, timeout=30, factory=_SQLiteConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        _ensure_sqlite_schema(connection, database_path)
        return connection
    except (OSError, sqlite3.Error) as exc:
        raise StoreError(f"本地数据库打开失败：{exc}") from exc


def _ensure_sqlite_schema(connection: sqlite3.Connection, database_path: Path) -> None:
    key = f"sqlite:{database_path}"
    if key in _schema_ready:
        return
    with _schema_lock:
        if key in _schema_ready:
            return
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS image3d_sessions (
                id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL,
                state TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS local_preferences (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER NOT NULL DEFAULT 0,
                prompt TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS deliverables (
                id TEXT PRIMARY KEY,
                task TEXT NOT NULL,
                name TEXT NOT NULL,
                pathname TEXT NOT NULL,
                url TEXT NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                content_type TEXT,
                uploader_id TEXT,
                uploader_name TEXT,
                uploader_username TEXT,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS background_removals (
                id TEXT PRIMARY KEY,
                original_name TEXT NOT NULL,
                png_data BLOB NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                uploader_id TEXT NOT NULL,
                uploader_name TEXT,
                uploader_username TEXT,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """CREATE INDEX IF NOT EXISTS background_removals_owner_created_idx
               ON background_removals (uploader_id, created_at DESC)"""
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS image3d_view_folders (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                views TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS image3d_color_drafts (
                id TEXT PRIMARY KEY,
                folder_id TEXT NOT NULL,
                data TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS image3d_color_schemes (
                id TEXT PRIMARY KEY,
                folder_id TEXT NOT NULL,
                name TEXT NOT NULL,
                views TEXT NOT NULL,
                analysis TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        connection.commit()
        _schema_ready.add(key)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def save_view_folder(name: str, views: dict[str, Any]) -> dict[str, Any]:
    folder_id = hashlib.sha256(f"{time.time_ns()}:{name}".encode()).hexdigest()[:32]
    created_at = time.time()
    serialized = json.dumps(views, ensure_ascii=False, separators=(",", ":"))
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        if database_url():
            connection.execute(
                "INSERT INTO image3d_view_folders (id, name, views, created_at) VALUES (%s, %s, %s::jsonb, %s)",
                (folder_id, name, serialized, created_at),
            )
        else:
            connection.execute(
                "INSERT INTO image3d_view_folders (id, name, views, created_at) VALUES (?, ?, ?, ?)",
                (folder_id, name, serialized, created_at),
            )
        connection.commit()
    return {"id": folder_id, "name": name, "views": views, "created_at": created_at}


def list_view_folders() -> list[dict[str, Any]]:
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        rows = connection.execute(
            "SELECT id, name, views, created_at FROM image3d_view_folders ORDER BY created_at DESC"
        ).fetchall()
    schemes_by_folder: dict[str, list[dict[str, Any]]] = {}
    for scheme in list_color_schemes():
        schemes_by_folder.setdefault(scheme["folder_id"], []).append(scheme)
    result = []
    for row in rows:
        views = row["views"]
        if isinstance(views, str):
            views = json.loads(views)
        result.append({
            "id": row["id"], "name": row["name"], "views": views,
            "created_at": float(row["created_at"]),
            "color_schemes": schemes_by_folder.get(row["id"], []),
        })
    return result


def delete_view_folder(folder_id: str) -> bool:
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        placeholder = "%s" if database_url() else "?"
        connection.execute(f"DELETE FROM image3d_color_drafts WHERE folder_id = {placeholder}", (folder_id,))
        connection.execute(f"DELETE FROM image3d_color_schemes WHERE folder_id = {placeholder}", (folder_id,))
        cursor = connection.execute(
            f"DELETE FROM image3d_view_folders WHERE id = {placeholder}", (folder_id,),
        )
        connection.commit()
    return cursor.rowcount > 0


def get_view_folder(folder_id: str) -> dict[str, Any] | None:
    return next((folder for folder in list_view_folders() if folder["id"] == folder_id), None)


def save_color_draft(folder_id: str, data: dict[str, Any]) -> dict[str, Any]:
    draft_id = hashlib.sha256(f"draft:{time.time_ns()}:{folder_id}".encode()).hexdigest()[:32]
    now = time.time()
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        if database_url():
            connection.execute(
                "INSERT INTO image3d_color_drafts (id, folder_id, data, created_at, updated_at) VALUES (%s, %s, %s::jsonb, %s, %s)",
                (draft_id, folder_id, serialized, now, now),
            )
        else:
            connection.execute(
                "INSERT INTO image3d_color_drafts (id, folder_id, data, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (draft_id, folder_id, serialized, now, now),
            )
        connection.commit()
    return {"id": draft_id, "folder_id": folder_id, **data, "created_at": now, "updated_at": now}


def load_color_draft(draft_id: str) -> dict[str, Any] | None:
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        placeholder = "%s" if database_url() else "?"
        row = connection.execute(
            f"SELECT id, folder_id, data, created_at, updated_at FROM image3d_color_drafts WHERE id = {placeholder}",
            (draft_id,),
        ).fetchone()
    if not row:
        return None
    data = row["data"] if not isinstance(row["data"], str) else json.loads(row["data"])
    return {"id": row["id"], "folder_id": row["folder_id"], **data,
            "created_at": float(row["created_at"]), "updated_at": float(row["updated_at"])}


def update_color_draft(draft_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
    current = load_color_draft(draft_id)
    if not current:
        return None
    payload = {key: value for key, value in current.items() if key not in {"id", "folder_id", "created_at", "updated_at"}}
    payload.update(data)
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    now = time.time()
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        placeholder = "%s" if database_url() else "?"
        cast = "::jsonb" if database_url() else ""
        connection.execute(
            f"UPDATE image3d_color_drafts SET data = {placeholder}{cast}, updated_at = {placeholder} WHERE id = {placeholder}",
            (serialized, now, draft_id),
        )
        connection.commit()
    return load_color_draft(draft_id)


def save_color_scheme(folder_id: str, name: str, views: dict[str, Any], analysis: dict[str, Any]) -> dict[str, Any]:
    scheme_id = hashlib.sha256(f"scheme:{time.time_ns()}:{folder_id}".encode()).hexdigest()[:32]
    now = time.time()
    views_json = json.dumps(views, ensure_ascii=False, separators=(",", ":"))
    analysis_json = json.dumps(analysis, ensure_ascii=False, separators=(",", ":"))
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        if database_url():
            connection.execute(
                "INSERT INTO image3d_color_schemes (id, folder_id, name, views, analysis, created_at) VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s)",
                (scheme_id, folder_id, name, views_json, analysis_json, now),
            )
        else:
            connection.execute(
                "INSERT INTO image3d_color_schemes (id, folder_id, name, views, analysis, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (scheme_id, folder_id, name, views_json, analysis_json, now),
            )
        connection.commit()
    return {"id": scheme_id, "folder_id": folder_id, "name": name, "views": views,
            "analysis": analysis, "created_at": now}


def list_color_schemes() -> list[dict[str, Any]]:
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        rows = connection.execute(
            "SELECT id, folder_id, name, views, analysis, created_at FROM image3d_color_schemes ORDER BY created_at DESC"
        ).fetchall()
    result = []
    for row in rows:
        views = row["views"] if not isinstance(row["views"], str) else json.loads(row["views"])
        analysis = row["analysis"] if not isinstance(row["analysis"], str) else json.loads(row["analysis"])
        result.append({"id": row["id"], "folder_id": row["folder_id"], "name": row["name"],
                       "views": views, "analysis": analysis, "created_at": float(row["created_at"])})
    return result


def create_session(session_id: str, token: str, state: dict[str, Any]) -> int:
    serialized = json.dumps(state, ensure_ascii=False)
    if database_url():
        with _connect_postgres() as connection:
            connection.execute(
                "INSERT INTO image3d_sessions (id, token_hash, state) VALUES (%s, %s, %s::jsonb)",
                (session_id, token_hash(token), serialized),
            )
            connection.commit()
    else:
        with _connect_sqlite() as connection:
            connection.execute(
                "INSERT INTO image3d_sessions (id, token_hash, state) VALUES (?, ?, ?)",
                (session_id, token_hash(token), serialized),
            )
            connection.commit()
    return 1


def load_session(session_id: str, token: str) -> tuple[dict[str, Any], int]:
    if database_url():
        with _connect_postgres() as connection:
            row = connection.execute(
                "SELECT token_hash, state, version FROM image3d_sessions WHERE id = %s",
                (session_id,),
            ).fetchone()
    else:
        with _connect_sqlite() as connection:
            row = connection.execute(
                "SELECT token_hash, state, version FROM image3d_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
    if not row or not hmac.compare_digest(row["token_hash"], token_hash(token)):
        raise SessionNotFound("会话不存在或访问令牌无效")
    state = row["state"]
    if isinstance(state, str):
        state = json.loads(state)
    return state, int(row["version"])


def save_session(session_id: str, state: dict[str, Any], expected_version: int) -> int:
    serialized = json.dumps(state, ensure_ascii=False)
    if database_url():
        with _connect_postgres() as connection:
            cursor = connection.execute(
                """
                UPDATE image3d_sessions
                   SET state = %s::jsonb, version = version + 1, updated_at = NOW()
                 WHERE id = %s AND version = %s
                """,
                (serialized, session_id, expected_version),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise SessionConflict("会话已被另一个请求更新，请刷新后重试")
            connection.commit()
    else:
        with _connect_sqlite() as connection:
            cursor = connection.execute(
                """
                UPDATE image3d_sessions
                   SET state = ?, version = version + 1, updated_at = CURRENT_TIMESTAMP
                 WHERE id = ? AND version = ?
                """,
                (serialized, session_id, expected_version),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                raise SessionConflict("会话已被另一个请求更新，请刷新后重试")
            connection.commit()
    return expected_version + 1


def list_local_sessions(limit: int = 200) -> list[dict[str, Any]]:
    if not local_library_available():
        raise StoreError("本地作品库仅在本机存储模式下可用")
    with _connect_sqlite() as connection:
        rows = connection.execute(
            """
            SELECT id, state, version, created_at, updated_at
              FROM image3d_sessions
             ORDER BY updated_at DESC
             LIMIT ?
            """,
            (max(1, min(int(limit), 500)),),
        ).fetchall()
    result = []
    for row in rows:
        try:
            state = json.loads(row["state"]) if isinstance(row["state"], str) else row["state"]
        except (TypeError, json.JSONDecodeError):
            continue
        result.append({
            "id": row["id"],
            "state": state,
            "version": int(row["version"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
    return result


def save_deliverable(record: dict[str, Any]) -> dict[str, Any]:
    """Remember who uploaded a shared asset and under which business type."""
    if database_url():
        with _connect_postgres() as connection:
            connection.execute(
                """INSERT INTO deliverables
                   (id, task, name, pathname, url, size_bytes, content_type,
                    uploader_id, uploader_name, uploader_username, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    record["id"], record["task"], record["name"], record["pathname"],
                    record["url"], int(record.get("size_bytes") or 0), record.get("content_type"),
                    record.get("uploader_id"), record.get("uploader_name"),
                    record.get("uploader_username"), float(record.get("created_at") or 0),
                ),
            )
            connection.commit()
    else:
        with _connect_sqlite() as connection:
            connection.execute(
                """INSERT INTO deliverables
                   (id, task, name, pathname, url, size_bytes, content_type,
                    uploader_id, uploader_name, uploader_username, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record["id"], record["task"], record["name"], record["pathname"],
                    record["url"], int(record.get("size_bytes") or 0), record.get("content_type"),
                    record.get("uploader_id"), record.get("uploader_name"),
                    record.get("uploader_username"), float(record.get("created_at") or 0),
                ),
            )
            connection.commit()
    return record


def list_deliverables(limit: int = 500) -> list[dict[str, Any]]:
    """Shared assets ordered from newest to oldest."""
    if database_url():
        with _connect_postgres() as connection:
            rows = connection.execute(
                """SELECT id, task, name, pathname, url, size_bytes, content_type,
                          uploader_id, uploader_name, uploader_username, created_at
                   FROM deliverables ORDER BY created_at DESC LIMIT %s""",
                (int(limit),),
            ).fetchall()
    else:
        with _connect_sqlite() as connection:
            rows = connection.execute(
                """SELECT id, task, name, pathname, url, size_bytes, content_type,
                          uploader_id, uploader_name, uploader_username, created_at
                   FROM deliverables ORDER BY created_at DESC LIMIT ?""",
                (int(limit),),
            ).fetchall()
    return [dict(row) for row in rows]


def delete_deliverable(deliverable_id: str) -> bool:
    """Remove the record of a shared asset."""
    if database_url():
        with _connect_postgres() as connection:
            connection.execute("DELETE FROM deliverables WHERE id = %s", (deliverable_id,))
            connection.commit()
    else:
        with _connect_sqlite() as connection:
            connection.execute("DELETE FROM deliverables WHERE id = ?", (deliverable_id,))
            connection.commit()
    return True


def save_background_removal(record: dict[str, Any]) -> dict[str, Any]:
    """Save a generated transparent PNG and its account ownership in the database."""
    values = (
        record["id"], record["original_name"], record["png_data"],
        int(record.get("size_bytes") or 0), int(record["width"]), int(record["height"]),
        record.get("uploader_id"), record.get("uploader_name"),
        record.get("uploader_username"), float(record.get("created_at") or 0),
    )
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        placeholders = ", ".join(["%s"] * len(values)) if database_url() else ", ".join(["?"] * len(values))
        connection.execute(
            f"""INSERT INTO background_removals
                (id, original_name, png_data, size_bytes, width, height,
                 uploader_id, uploader_name, uploader_username, created_at)
                VALUES ({placeholders})""",
            values,
        )
        connection.commit()
    return record


def list_background_removals(uploader_id: str, limit: int = 30) -> list[dict[str, Any]]:
    """Return the signed-in user's newest transparent PNG records."""
    bounded_limit = max(1, min(int(limit), 100))
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        placeholder = "%s" if database_url() else "?"
        rows = connection.execute(
            f"""SELECT id, original_name, size_bytes, width, height,
                       uploader_id, uploader_name, uploader_username, created_at
                  FROM background_removals
                 WHERE uploader_id = {placeholder}
                 ORDER BY created_at DESC
                 LIMIT {placeholder}""",
            (uploader_id, bounded_limit),
        ).fetchall()
    return [dict(row) for row in rows]


def get_background_removal(removal_id: str, uploader_id: str) -> dict[str, Any] | None:
    """Load one PNG only when it belongs to the signed-in account."""
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        placeholder = "%s" if database_url() else "?"
        row = connection.execute(
            f"""SELECT id, original_name, png_data, size_bytes, width, height,
                       uploader_id, uploader_name, uploader_username, created_at
                  FROM background_removals
                 WHERE id = {placeholder} AND uploader_id = {placeholder}""",
            (removal_id, uploader_id),
        ).fetchone()
    return dict(row) if row else None


def get_background_removals(removal_ids: list[str], uploader_id: str) -> list[dict[str, Any]]:
    """Load an ordered batch only when every PNG belongs to the signed-in account."""
    unique_ids = list(dict.fromkeys(removal_ids))
    if not unique_ids:
        return []
    with (_connect_postgres() if database_url() else _connect_sqlite()) as connection:
        placeholder = "%s" if database_url() else "?"
        id_placeholders = ", ".join([placeholder] * len(unique_ids))
        rows = connection.execute(
            f"""SELECT id, original_name, png_data, size_bytes, width, height,
                       uploader_id, uploader_name, uploader_username, created_at
                  FROM background_removals
                 WHERE uploader_id = {placeholder} AND id IN ({id_placeholders})""",
            (uploader_id, *unique_ids),
        ).fetchall()
    by_id = {row["id"]: dict(row) for row in rows}
    return [by_id[item_id] for item_id in unique_ids if item_id in by_id]


def rotate_local_session_token(session_id: str, token: str) -> dict[str, Any]:
    """Issue a fresh task token when the local owner reopens a library item."""
    if not local_library_available():
        raise StoreError("本地作品库仅在本机存储模式下可用")
    with _connect_sqlite() as connection:
        row = connection.execute(
            "SELECT state FROM image3d_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            raise SessionNotFound("作品记录不存在")
        connection.execute(
            "UPDATE image3d_sessions SET token_hash = ? WHERE id = ?",
            (token_hash(token), session_id),
        )
        connection.commit()
    state = row["state"]
    return json.loads(state) if isinstance(state, str) else state


def update_local_session_library(session_id: str, values: dict[str, Any]) -> dict[str, Any]:
    if not local_library_available():
        raise StoreError("本地作品库仅在本机存储模式下可用")
    with _connect_sqlite() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT state, version FROM image3d_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            connection.rollback()
            raise SessionNotFound("作品记录不存在")
        state = json.loads(row["state"]) if isinstance(row["state"], str) else row["state"]
        library = state.setdefault("library", {})
        library.update(values)
        state["updated_at"] = int(time.time())
        serialized = json.dumps(state, ensure_ascii=False)
        connection.execute(
            """
            UPDATE image3d_sessions
               SET state = ?, version = version + 1, updated_at = CURRENT_TIMESTAMP
             WHERE id = ?
            """,
            (serialized, session_id),
        )
        connection.commit()
    return state


def load_local_preferences() -> dict[str, Any]:
    if not local_library_available():
        return {"enabled": False, "prompt": "", "updated_at": None}
    with _connect_sqlite() as connection:
        row = connection.execute(
            "SELECT enabled, prompt, updated_at FROM local_preferences WHERE id = 1"
        ).fetchone()
    if not row:
        return {"enabled": False, "prompt": "", "updated_at": None}
    return {
        "enabled": bool(row["enabled"]),
        "prompt": row["prompt"] or "",
        "updated_at": row["updated_at"],
    }


def save_local_preferences(enabled: bool, prompt: str) -> dict[str, Any]:
    if not local_library_available():
        raise StoreError("个人偏好仅在本机存储模式下可用")
    with _connect_sqlite() as connection:
        connection.execute(
            """
            INSERT INTO local_preferences (id, enabled, prompt, updated_at)
            VALUES (1, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET
                enabled = excluded.enabled,
                prompt = excluded.prompt,
                updated_at = CURRENT_TIMESTAMP
            """,
            (1 if enabled else 0, prompt),
        )
        connection.commit()
    return load_local_preferences()


class PublicBlobStore:
    """Use Vercel Blob when configured, otherwise persist files under ``var/blobs``."""

    def __init__(self) -> None:
        self.local = not bool(_configured("BLOB_READ_WRITE_TOKEN"))

    def put(self, pathname: str, data: bytes, content_type: str) -> str:
        if self.local:
            relative = PurePosixPath(pathname)
            if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
                raise StoreError("本地文件路径无效")
            destination = local_blob_root().joinpath(*relative.parts)
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
            except OSError as exc:
                raise StoreError(f"本地文件保存失败：{exc}") from exc
            return f"{LOCAL_BLOB_URL_PREFIX}{relative.as_posix()}"

        try:
            blob = put_blob(
                pathname,
                data,
                access="public",
                content_type=content_type,
                add_random_suffix=False,
            )
            return blob.url
        except Exception as exc:
            raise StoreError("Vercel Blob 保存失败") from exc

    def list(self, prefix: str, limit: int = 100) -> list[dict]:
        """List newest public blobs under a controlled prefix."""
        if self.local:
            base = local_blob_root() / prefix
            if not base.is_dir():
                return []
            files = sorted(
                (path for path in base.rglob("*") if path.is_file()),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )[:limit]
            return [{
                "url": f"{LOCAL_BLOB_URL_PREFIX}{path.relative_to(local_blob_root()).as_posix()}",
                "pathname": path.relative_to(local_blob_root()).as_posix(),
                "size": path.stat().st_size,
                "uploaded_at": path.stat().st_mtime,
            } for path in files]

        if list_objects is None:
            raise StoreError("Vercel Blob SDK 不支持素材列表")
        try:
            result = list_objects(prefix=prefix, limit=limit)
            blobs = result.blobs if hasattr(result, "blobs") else result.get("blobs", [])
            return [{
                "url": blob.url if hasattr(blob, "url") else blob["url"],
                "pathname": blob.pathname if hasattr(blob, "pathname") else blob["pathname"],
                "size": blob.size if hasattr(blob, "size") else blob["size"],
                "uploaded_at": blob.uploaded_at if hasattr(blob, "uploaded_at") else blob["uploaded_at"],
            } for blob in blobs]
        except Exception as exc:
            raise StoreError("Vercel Blob 素材列表读取失败") from exc
