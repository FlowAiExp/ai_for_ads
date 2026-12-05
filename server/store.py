"""SQLite-backed Store matching docs/web-service-contract.md §6 & §10.

Designed behind a clean Store interface so migrating to PostgreSQL later only
requires swapping this module while keeping HTTP routes and runner untouched.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir = self.data_dir / "assets"
        self.videos_dir = self.data_dir / "videos"
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.videos_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "app.db"
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS assets (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS products (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    image_asset_ids_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS videos (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    product_id TEXT,
                    name TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    poster_asset_id TEXT,
                    file_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    generated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    pipeline_run_id TEXT,
                    status TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    chain TEXT NOT NULL,
                    chain_version TEXT NOT NULL,
                    product_id TEXT,
                    inputs_json TEXT NOT NULL,
                    stages_json TEXT NOT NULL,
                    video_json TEXT NOT NULL,
                    parent_run_id TEXT,
                    error_json TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS run_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    type TEXT NOT NULL,
                    stage TEXT,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_run_events_run_id ON run_events(run_id, seq);

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    key TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    # ------------------------------------------------------------------
    # Assets
    # ------------------------------------------------------------------
    def create_asset(
        self,
        *,
        kind: str,
        filename: str,
        content_type: str,
        size_bytes: int,
        sha256: str,
        file_path: str,
        asset_id: str | None = None,
    ) -> dict[str, Any]:
        aid = asset_id or new_id("asset")
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO assets (id, kind, filename, content_type, size_bytes, sha256, file_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (aid, kind, filename, content_type, size_bytes, sha256, file_path, now),
            )
        return self.get_asset(aid)  # type: ignore[return-value]

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
        if not row:
            return None
        return {
            "asset_id": row["id"],
            "id": row["id"],
            "kind": row["kind"],
            "filename": row["filename"],
            "content_type": row["content_type"],
            "size_bytes": row["size_bytes"],
            "sha256": row["sha256"],
            "file_path": row["file_path"],
            "url": f"/api/v1/assets/{row['id']}/content",
            "created_at": row["created_at"],
        }

    # ------------------------------------------------------------------
    # Products
    # ------------------------------------------------------------------
    def _hydrate_product(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        image_ids: list[str] = json.loads(row["image_asset_ids_json"] or "[]")
        images = []
        for aid in image_ids:
            arow = conn.execute("SELECT id, filename FROM assets WHERE id = ?", (aid,)).fetchone()
            if arow:
                images.append(
                    {
                        "asset_id": arow["id"],
                        "name": arow["filename"],
                        "url": f"/api/v1/assets/{arow['id']}/content",
                    }
                )
        vrows = conn.execute(
            "SELECT * FROM videos WHERE product_id = ? ORDER BY generated_at DESC",
            (row["id"],),
        ).fetchall()
        videos = [self._video_dto(v) for v in vrows]
        return {
            "id": row["id"],
            "name": row["name"],
            "detail": row["detail"],
            "images": images,
            "videos": videos,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _video_dto(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "run_id": row["run_id"],
            "product_id": row["product_id"],
            "name": row["name"],
            "note": row["note"],
            "url": f"/api/v1/videos/{row['id']}/content",
            "poster": f"/api/v1/assets/{row['poster_asset_id']}/content" if row["poster_asset_id"] else "",
            "sha256": row["sha256"],
            "size_bytes": row["size_bytes"],
            "generated_at": row["generated_at"],
        }

    def list_products(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM products ORDER BY updated_at DESC").fetchall()
            return [self._hydrate_product(conn, r) for r in rows]

    def get_product(self, product_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            if not row:
                return None
            return self._hydrate_product(conn, row)

    def find_product_by_name(self, name: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM products WHERE name = ? LIMIT 1", (name.strip(),)).fetchone()
            if not row:
                return None
            return self._hydrate_product(conn, row)

    def create_product(self, *, name: str, detail: str, image_asset_ids: list[str]) -> dict[str, Any]:
        pid = new_id("prd")
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO products (id, name, detail, image_asset_ids_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pid, name.strip(), detail.strip(), json.dumps(image_asset_ids), now, now),
            )
            row = conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
            return self._hydrate_product(conn, row)

    def update_product(
        self,
        product_id: str,
        *,
        name: str | None = None,
        detail: str | None = None,
        image_asset_ids: list[str] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            if not row:
                return None
            new_name = row["name"] if name is None else name.strip()
            new_detail = row["detail"] if detail is None else detail.strip()
            new_imgs = row["image_asset_ids_json"] if image_asset_ids is None else json.dumps(image_asset_ids)
            now = utc_now()
            conn.execute(
                """
                UPDATE products
                SET name = ?, detail = ?, image_asset_ids_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, new_detail, new_imgs, now, product_id),
            )
            updated = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
            return self._hydrate_product(conn, updated)

    def delete_product(self, product_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
            conn.execute("UPDATE videos SET product_id = NULL WHERE product_id = ?", (product_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Videos
    # ------------------------------------------------------------------
    def create_video(
        self,
        *,
        run_id: str,
        product_id: str | None,
        name: str,
        file_path: str,
        sha256: str,
        size_bytes: int,
        poster_asset_id: str | None = None,
        note: str = "",
        video_id: str | None = None,
    ) -> dict[str, Any]:
        vid = video_id or new_id("vid")
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO videos (id, run_id, product_id, name, note, poster_asset_id, file_path, sha256, size_bytes, generated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (vid, run_id, product_id, name, note, poster_asset_id, file_path, sha256, size_bytes, now),
            )
            if product_id:
                conn.execute("UPDATE products SET updated_at = ? WHERE id = ?", (now, product_id))
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (vid,)).fetchone()
            return self._video_dto(row)

    def get_video(self, video_id: str) -> tuple[dict[str, Any], str] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            if not row:
                return None
            return self._video_dto(row), row["file_path"]

    def update_video_note(self, video_id: str, note: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            cur = conn.execute("UPDATE videos SET note = ? WHERE id = ?", (note.strip()[:200], video_id))
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            return self._video_dto(row)

    # ------------------------------------------------------------------
    # Runs & Idempotency
    # ------------------------------------------------------------------
    def check_idempotency(self, key: str) -> str | None:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM idempotency_keys WHERE created_at < ?", (cutoff,))
            row = conn.execute("SELECT run_id FROM idempotency_keys WHERE key = ?", (key,)).fetchone()
            return row["run_id"] if row else None

    def save_idempotency(self, key: str, run_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO idempotency_keys (key, run_id, created_at) VALUES (?, ?, ?)",
                (key, run_id, utc_now()),
            )

    def _display_status(self, internal_status: str) -> str:
        # Per docs/web-service-contract.md §4:
        # Page only sees queued / completed / cancelled; failed & paused map to queued.
        if internal_status == "completed":
            return "completed"
        if internal_status == "cancelled":
            return "cancelled"
        return "queued"

    def _compute_progress(self, status: str, stages: list[dict[str, Any]], video: dict[str, Any]) -> int:
        if status == "completed":
            return 100
        if status == "cancelled":
            return 0
        total = max(1, len(stages))
        done = sum(1 for st in stages if st.get("status") in {"succeeded", "skipped"})
        running = any(st.get("status") == "running" for st in stages)
        pct = int(round((done / total) * 100))
        if running and pct < 90:
            pct = min(90, pct + int(round(50 / total)))
        if video.get("status") in {"submitted", "processing"}:
            pct = max(pct, 80)
        return min(95, pct)

    def _run_dto(self, conn: sqlite3.Connection, row: sqlite3.Row, *, include_internal_error: bool = False) -> dict[str, Any]:
        stages = json.loads(row["stages_json"] or "[]")
        video = json.loads(row["video_json"] or "{}")
        inputs = json.loads(row["inputs_json"] or "{}")
        status = row["status"]
        display_status = self._display_status(status)
        progress = self._compute_progress(status, stages, video)

        video_url = None
        video_record = None
        if video.get("artifact_id"):
            vrow = conn.execute("SELECT * FROM videos WHERE id = ?", (video["artifact_id"],)).fetchone()
            if vrow:
                video_record = self._video_dto(vrow)
                video_url = video_record["url"]

        dto: dict[str, Any] = {
            "id": row["id"],
            "run_id": row["id"],
            "pipeline_run_id": row["pipeline_run_id"],
            "status": status,
            "display_status": display_status,
            "progress": progress,
            "mode": row["mode"],
            "chain": row["chain"],
            "chain_version": row["chain_version"],
            "product_id": row["product_id"],
            "inputs": inputs,
            "stages": stages,
            "video": {
                **video,
                "url": video_url,
                "record": video_record,
            },
            "parent_run_id": row["parent_run_id"],
            "error": json.loads(row["error_json"]) if (include_internal_error and row["error_json"]) else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        return dto

    def create_run(
        self,
        *,
        mode: str,
        chain: str,
        chain_version: str,
        product_id: str | None,
        inputs: dict[str, Any],
        stages: list[dict[str, Any]],
        video: dict[str, Any],
        parent_run_id: str | None = None,
    ) -> dict[str, Any]:
        rid = new_id("run")
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    id, pipeline_run_id, status, mode, chain, chain_version, product_id,
                    inputs_json, stages_json, video_json, parent_run_id, error_json,
                    cancel_requested, created_at, updated_at
                )
                VALUES (?, NULL, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)
                """,
                (
                    rid,
                    mode,
                    chain,
                    chain_version,
                    product_id,
                    json.dumps(inputs, ensure_ascii=False),
                    json.dumps(stages, ensure_ascii=False),
                    json.dumps(video, ensure_ascii=False),
                    parent_run_id,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (rid,)).fetchone()
            return self._run_dto(conn, row)

    def get_run(self, run_id: str, *, include_internal_error: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None
            return self._run_dto(conn, row, include_internal_error=include_internal_error)

    def list_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [self._run_dto(conn, r) for r in rows]

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        pipeline_run_id: str | None = None,
        stages: list[dict[str, Any]] | None = None,
        video: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        clear_error: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None
            next_status = status if status is not None else row["status"]
            next_prid = pipeline_run_id if pipeline_run_id is not None else row["pipeline_run_id"]
            next_stages = json.dumps(stages, ensure_ascii=False) if stages is not None else row["stages_json"]
            next_video = json.dumps(video, ensure_ascii=False) if video is not None else row["video_json"]
            if clear_error:
                next_error = None
            elif error is not None:
                next_error = json.dumps(error, ensure_ascii=False)
            else:
                next_error = row["error_json"]
            now = utc_now()
            conn.execute(
                """
                UPDATE runs
                SET status = ?, pipeline_run_id = ?, stages_json = ?, video_json = ?, error_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_status, next_prid, next_stages, next_video, next_error, now, run_id),
            )
            updated = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return self._run_dto(conn, updated)

    def request_cancel(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None
            now = utc_now()
            next_status = row["status"]
            if next_status in {"queued", "running", "paused", "failed"}:
                next_status = "cancelled"
            conn.execute(
                "UPDATE runs SET cancel_requested = 1, status = ?, updated_at = ? WHERE id = ?",
                (next_status, now, run_id),
            )
            updated = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return self._run_dto(conn, updated)

    def is_cancel_requested(self, run_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT cancel_requested FROM runs WHERE id = ?", (run_id,)).fetchone()
            return bool(row and row["cancel_requested"])

    def append_event(self, run_id: str, event_type: str, stage: str | None = None, payload: dict[str, Any] | None = None) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO run_events (run_id, ts, type, stage, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, utc_now(), event_type, stage, json.dumps(payload or {}, ensure_ascii=False)),
            )

    def list_events(self, run_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM run_events WHERE run_id = ? ORDER BY seq ASC LIMIT ?",
                (run_id, limit),
            ).fetchall()
        return [
            {
                "seq": r["seq"],
                "run_id": r["run_id"],
                "ts": r["ts"],
                "type": r["type"],
                "stage": r["stage"],
                "payload": json.loads(r["payload_json"] or "{}"),
            }
            for r in rows
        ]

    def recover_inflight_runs(self) -> list[str]:
        """On server startup, mark interrupted running runs as paused so they are not blindly re-submitted."""
        recovered: list[str] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, status, stages_json, video_json FROM runs WHERE status IN ('queued', 'running', 'video_submitted', 'video_processing')"
            ).fetchall()
            now = utc_now()
            for r in rows:
                if r["status"] == "queued":
                    recovered.append(r["id"])
                    continue
                stages = json.loads(r["stages_json"] or "[]")
                for st in stages:
                    if st.get("status") == "running":
                        st["status"] = "unknown"
                conn.execute(
                    "UPDATE runs SET status = 'paused', stages_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(stages, ensure_ascii=False), now, r["id"]),
                )
                conn.execute(
                    "INSERT INTO run_events (run_id, ts, type, stage, payload_json) VALUES (?, ?, ?, NULL, ?)",
                    (
                        r["id"],
                        now,
                        "server.recovered",
                        json.dumps({"previous_status": r["status"], "note": "Service restarted while run was in progress; marked paused to prevent duplicate billing."}),
                    ),
                )
        return recovered
