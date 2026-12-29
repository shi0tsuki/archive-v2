# -*- coding: utf-8 -*-
"""V2.0 双库 SQLite WAL 状态机与仓库层（供核心流水线、FastAPI 复核台与双轨导出统一调用）。

数据库布局（每批次独立目录 workspaces/<batch_id>/）：
  - state.db：轻量元数据与状态机（batches, persons, pages, materials, material_pages, clusters, audit_logs）
  - ocr_blobs.db：zlib 压缩完整 OCR 坐标行（ocr_blobs）+ float16 归一化 Embedding 向量（page_embeddings）
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
import uuid
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

try:
    import msvcrt  # type: ignore
except ImportError:
    msvcrt = None  # type: ignore

import numpy as np

from .paths import get_batch_paths, get_paths, sanitize_batch_dir_name


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    return conn


STATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    input_root TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'bulk',                -- bulk | incremental
    status TEXT NOT NULL DEFAULT 'pending',           -- pending | running | paused | review | exported | failed
    current_stage TEXT NOT NULL DEFAULT 'idle',
    progress_json TEXT NOT NULL DEFAULT '{}',
    rules_version TEXT,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS persons (
    person_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    folder_name TEXT NOT NULL,
    expected_name TEXT NOT NULL,
    dominant_name TEXT,
    whole_folder_mismatch INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 0,
    blank_count INTEGER NOT NULL DEFAULT 0,
    foreign_count INTEGER NOT NULL DEFAULT 0,
    foreign_confirmed INTEGER NOT NULL DEFAULT 0,
    review_pending_count INTEGER NOT NULL DEFAULT 0,
    stage_status TEXT NOT NULL DEFAULT 'imported',
    export_status TEXT NOT NULL DEFAULT 'pending',
    updated_at REAL NOT NULL,
    UNIQUE(batch_id, folder_name),
    FOREIGN KEY (batch_id) REFERENCES batches(batch_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS pages (
    page_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    abs_path TEXT NOT NULL,
    file_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    rotation_deg INTEGER NOT NULL DEFAULT 0,          -- 0 | 90 | 180 | 270
    is_blank INTEGER NOT NULL DEFAULT 0,
    blank_reason TEXT,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    has_red_seal INTEGER NOT NULL DEFAULT 0,
    red_seal_ratio REAL NOT NULL DEFAULT 0.0,
    avg_conf REAL NOT NULL DEFAULT 0.0,
    low_conf_ratio REAL NOT NULL DEFAULT 0.0,
    char_count INTEGER NOT NULL DEFAULT 0,
    line_count INTEGER NOT NULL DEFAULT 0,
    merged_title TEXT,
    corner_badges_json TEXT NOT NULL DEFAULT '[]',
    header_text TEXT NOT NULL DEFAULT '',
    footer_text TEXT NOT NULL DEFAULT '',
    explicit_page_no INTEGER,
    explicit_page_total INTEGER,
    detected_names_json TEXT NOT NULL DEFAULT '[]',
    is_foreign INTEGER NOT NULL DEFAULT 0,
    foreign_reason TEXT,
    foreign_confirmed INTEGER NOT NULL DEFAULT 0,
    date_candidates_json TEXT NOT NULL DEFAULT '[]',
    table_cols_json TEXT NOT NULL DEFAULT '[]',
    preview_200 TEXT NOT NULL DEFAULT '',             -- 严格限长 200 字，防 state.db 膨胀
    thumb_rel_path TEXT,
    manual_lock INTEGER NOT NULL DEFAULT 0,
    lock_level TEXT NOT NULL DEFAULT 'none',          -- none | yellow | red
    stage_status TEXT NOT NULL DEFAULT 'imported',    -- imported|preprocessed|ocred|clustered|classified|vlm_queued|done
    ocr_ms REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL,
    UNIQUE(batch_id, rel_path),
    FOREIGN KEY (batch_id) REFERENCES batches(batch_id) ON DELETE CASCADE,
    FOREIGN KEY (person_id) REFERENCES persons(person_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS clusters (
    cluster_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'similar_review',      -- similar_review | reorder_doc
    label_hint TEXT,
    rep_material_id TEXT,
    rep_page_id INTEGER,
    member_count INTEGER NOT NULL DEFAULT 0,
    member_ids_json TEXT NOT NULL DEFAULT '[]',
    avg_similarity REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'pending',           -- pending | applied | dismissed
    updated_at REAL NOT NULL,
    FOREIGN KEY (batch_id) REFERENCES batches(batch_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS materials (
    material_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    person_id TEXT NOT NULL,
    cluster_id TEXT,
    sort_seq INTEGER NOT NULL DEFAULT 0,
    archive_code TEXT,
    category_no TEXT,                                 -- '1'..'10' | 'EXCLUDE' | NULL
    sub_category TEXT,                                -- '4-1'..'4-4' | '9-1'..'9-4' | NULL
    is_excluded INTEGER NOT NULL DEFAULT 0,
    exclude_reason TEXT,
    standard_title TEXT NOT NULL DEFAULT '未命名材料',
    document_date TEXT,
    date_candidates_json TEXT NOT NULL DEFAULT '[]',
    person_name_detected TEXT,
    name_conflict INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0.0,
    ambiguous_reason TEXT,
    source_stage TEXT NOT NULL DEFAULT 'rules',       -- fastpath | llm_qwen3 | vlm | manual | blank
    needs_review INTEGER NOT NULL DEFAULT 0,
    follow_status TEXT NOT NULL DEFAULT 'none',       -- none | suspected | confirmed
    manual_lock INTEGER NOT NULL DEFAULT 0,
    lock_level TEXT NOT NULL DEFAULT 'none',          -- none | yellow | red
    order_source TEXT NOT NULL DEFAULT 'l1',
    updated_at REAL NOT NULL,
    FOREIGN KEY (batch_id) REFERENCES batches(batch_id) ON DELETE CASCADE,
    FOREIGN KEY (person_id) REFERENCES persons(person_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS material_pages (
    material_id TEXT NOT NULL,
    page_id INTEGER NOT NULL,
    page_in_doc INTEGER NOT NULL,
    PRIMARY KEY (material_id, page_id),
    FOREIGN KEY (material_id) REFERENCES materials(material_id) ON DELETE CASCADE,
    FOREIGN KEY (page_id) REFERENCES pages(page_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    person_id TEXT,
    target_type TEXT NOT NULL,                        -- batch|person|material|page|rules|export|cluster
    target_id TEXT,
    action TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'user',
    before_json TEXT,
    after_json TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_persons_batch ON persons(batch_id);
CREATE INDEX IF NOT EXISTS idx_pages_person ON pages(person_id);
CREATE INDEX IF NOT EXISTS idx_pages_status ON pages(batch_id, stage_status);
CREATE INDEX IF NOT EXISTS idx_pages_foreign ON pages(batch_id, is_foreign, foreign_confirmed);
CREATE INDEX IF NOT EXISTS idx_materials_person ON materials(person_id, sort_seq);
CREATE INDEX IF NOT EXISTS idx_materials_review ON materials(batch_id, needs_review, is_excluded);
CREATE INDEX IF NOT EXISTS idx_mp_page ON material_pages(page_id);
CREATE INDEX IF NOT EXISTS idx_clusters_batch ON clusters(batch_id, kind, status);
"""

BLOB_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ocr_blobs (
    page_id INTEGER PRIMARY KEY,
    codec TEXT NOT NULL DEFAULT 'zlib',
    raw_bytes INTEGER NOT NULL,
    compressed_bytes INTEGER NOT NULL,
    payload BLOB NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS page_embeddings (
    page_id INTEGER PRIMARY KEY,
    dim INTEGER NOT NULL,
    dtype TEXT NOT NULL DEFAULT 'float16',
    vector BLOB NOT NULL,
    updated_at REAL NOT NULL
);
"""


def _jload(val: Any, default: Any) -> Any:
    if val is None or val == "":
        return default
    if isinstance(val, (list, dict)):
        return val
    try:
        return json.loads(val)
    except Exception:
        return default


def _jdump(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False)


class BatchStore:
    """单个批次工作区的线程安全双库（state.db + ocr_blobs.db）操作封装。"""

    def __init__(self, batch_id: str, workspace_root: Optional[Path] = None) -> None:
        self.batch_id = batch_id
        if workspace_root is not None:
            self.root = Path(workspace_root)
            self.state_db_path = self.root / "state.db"
            self.ocr_blobs_db_path = self.root / "ocr_blobs.db"
            self.thumbs_dir = self.root / "thumbs"
            self.logs_dir = self.root / "logs"
            self.exports_dir = self.root / "exports"
        else:
            bp = get_batch_paths(batch_id)
            self.root = bp["root"]
            self.state_db_path = bp["state_db"]
            self.ocr_blobs_db_path = bp["ocr_blobs_db"]
            self.thumbs_dir = bp["thumbs"]
            self.logs_dir = bp["logs"]
            self.exports_dir = bp["exports"]

        for d in (self.root, self.thumbs_dir, self.logs_dir, self.exports_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self.state_conn = _connect(self.state_db_path)
        self.blob_conn = _connect(self.ocr_blobs_db_path)
        with self._lock:
            self.state_conn.executescript(STATE_SCHEMA_SQL)
            self.state_conn.commit()
            self.blob_conn.executescript(BLOB_SCHEMA_SQL)
            self.blob_conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self.state_conn.close()
            finally:
                self.blob_conn.close()

    def __enter__(self) -> "BatchStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Batches
    # ------------------------------------------------------------------
    def create_or_update_batch(
        self,
        *,
        name: str,
        input_root: str,
        mode: str = "bulk",
        status: str = "pending",
        rules_version: Optional[str] = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self.state_conn.execute(
                """
                INSERT INTO batches (batch_id, name, input_root, mode, status, rules_version, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_id) DO UPDATE SET
                    name = excluded.name,
                    input_root = excluded.input_root,
                    mode = excluded.mode,
                    rules_version = COALESCE(excluded.rules_version, batches.rules_version),
                    updated_at = excluded.updated_at
                """,
                (self.batch_id, name, input_root, mode, status, rules_version, now, now),
            )
            self.state_conn.commit()
        return self.get_batch() or {}

    def get_batch(self) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self.state_conn.execute(
                "SELECT * FROM batches WHERE batch_id = ?", (self.batch_id,)
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["progress"] = _jload(d.get("progress_json"), {})
        return d

    def update_batch_state(
        self,
        *,
        status: Optional[str] = None,
        current_stage: Optional[str] = None,
        progress: Optional[dict[str, Any]] = None,
        rules_version: Optional[str] = None,
        last_error: Optional[str] = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        params: list[Any] = [time.time()]
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if current_stage is not None:
            fields.append("current_stage = ?")
            params.append(current_stage)
        if progress is not None:
            fields.append("progress_json = ?")
            params.append(_jdump(progress))
        if rules_version is not None:
            fields.append("rules_version = ?")
            params.append(rules_version)
        if last_error is not None:
            fields.append("last_error = ?")
            params.append(last_error)
        params.append(self.batch_id)
        with self._lock:
            self.state_conn.execute(
                f"UPDATE batches SET {', '.join(fields)} WHERE batch_id = ?", params
            )
            self.state_conn.commit()

    def log_audit(
        self,
        *,
        target_type: str,
        action: str,
        target_id: Optional[str] = None,
        person_id: Optional[str] = None,
        actor: str = "user",
        before: Any = None,
        after: Any = None,
    ) -> None:
        with self._lock:
            self.state_conn.execute(
                """
                INSERT INTO audit_logs (
                    batch_id, person_id, target_type, target_id, action, actor,
                    before_json, after_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.batch_id,
                    person_id,
                    target_type,
                    target_id,
                    action,
                    actor,
                    _jdump(before) if before is not None else None,
                    _jdump(after) if after is not None else None,
                    time.time(),
                ),
            )
            self.state_conn.commit()

    # ------------------------------------------------------------------
    # Persons
    # ------------------------------------------------------------------
    def upsert_person(self, folder_name: str, expected_name: str) -> str:
        now = time.time()
        with self._lock:
            row = self.state_conn.execute(
                "SELECT person_id FROM persons WHERE batch_id = ? AND folder_name = ?",
                (self.batch_id, folder_name),
            ).fetchone()
            if row:
                return str(row["person_id"])
            pid = f"p_{uuid.uuid4().hex[:12]}"
            self.state_conn.execute(
                """
                INSERT INTO persons (person_id, batch_id, folder_name, expected_name, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pid, self.batch_id, folder_name, expected_name, now),
            )
            self.state_conn.commit()
            return pid

    def list_persons(
        self,
        *,
        filter_mode: str = "all",          # all | foreign | pending
        search: str = "",
        offset: int = 0,
        limit: int = 200,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["batch_id = ?"]
        params: list[Any] = [self.batch_id]
        if filter_mode == "foreign":
            clauses.append("(foreign_count > 0 OR whole_folder_mismatch = 1)")
        elif filter_mode == "pending":
            clauses.append("(foreign_count > 0 OR whole_folder_mismatch = 1 OR review_pending_count > 0)")
        if search.strip():
            clauses.append("(folder_name LIKE ? OR expected_name LIKE ? OR dominant_name LIKE ?)")
            like = f"%{search.strip()}%"
            params.extend([like, like, like])
        where = " AND ".join(clauses)
        order = (
            "CASE WHEN (foreign_count > 0 AND foreign_confirmed = 0) OR whole_folder_mismatch = 1 THEN 0 "
            "WHEN review_pending_count > 0 THEN 1 ELSE 2 END, "
            "review_pending_count DESC, folder_name ASC"
        )
        with self._lock:
            total = int(
                self.state_conn.execute(f"SELECT COUNT(*) FROM persons WHERE {where}", params).fetchone()[0]
            )
            rows = self.state_conn.execute(
                f"SELECT * FROM persons WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                [*params, int(limit), int(offset)],
            ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["whole_folder_mismatch"] = bool(d["whole_folder_mismatch"])
            d["foreign_confirmed"] = bool(d["foreign_confirmed"])
            items.append(d)
        return items, total

    def get_person(self, person_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self.state_conn.execute(
                "SELECT * FROM persons WHERE person_id = ?", (person_id,)
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["whole_folder_mismatch"] = bool(d["whole_folder_mismatch"])
        d["foreign_confirmed"] = bool(d["foreign_confirmed"])
        return d

    def refresh_person_stats(self, person_id: Optional[str] = None) -> None:
        with self._lock:
            if person_id:
                pids = [person_id]
            else:
                pids = [
                    str(r["person_id"])
                    for r in self.state_conn.execute(
                        "SELECT person_id FROM persons WHERE batch_id = ?", (self.batch_id,)
                    ).fetchall()
                ]
            now = time.time()
            for pid in pids:
                p_stats = self.state_conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN is_blank = 1 THEN 1 ELSE 0 END) AS blanks,
                        SUM(CASE WHEN is_foreign = 1 THEN 1 ELSE 0 END) AS foreigns,
                        SUM(CASE WHEN is_foreign = 1 AND foreign_confirmed = 0 THEN 1 ELSE 0 END) AS unconfirmed_foreigns
                    FROM pages WHERE person_id = ?
                    """,
                    (pid,),
                ).fetchone()
                m_stats = self.state_conn.execute(
                    """
                    SELECT SUM(CASE WHEN needs_review = 1 AND is_excluded = 0 THEN 1 ELSE 0 END) AS pending
                    FROM materials WHERE person_id = ?
                    """,
                    (pid,),
                ).fetchone()
                total_f = int(p_stats["foreigns"] or 0)
                unconf_f = int(p_stats["unconfirmed_foreigns"] or 0)
                self.state_conn.execute(
                    """
                    UPDATE persons SET
                        page_count = ?,
                        blank_count = ?,
                        foreign_count = ?,
                        foreign_confirmed = ?,
                        review_pending_count = ?,
                        updated_at = ?
                    WHERE person_id = ?
                    """,
                    (
                        int(p_stats["total"] or 0),
                        int(p_stats["blanks"] or 0),
                        total_f,
                        1 if (total_f > 0 and unconf_f == 0) else 0,
                        int(m_stats["pending"] or 0),
                        now,
                        pid,
                    ),
                )
            self.state_conn.commit()

    # ------------------------------------------------------------------
    # Pages + Blobs + Embeddings
    # ------------------------------------------------------------------
    def upsert_page(
        self,
        *,
        person_id: str,
        rel_path: str,
        abs_path: str,
        file_bytes: int,
        sha256: Optional[str] = None,
        width: int = 0,
        height: int = 0,
        rotation_deg: int = 0,
        is_blank: bool = False,
        blank_reason: Optional[str] = None,
        is_duplicate: bool = False,
        thumb_rel_path: Optional[str] = None,
        stage_status: str = "imported",
    ) -> int:
        now = time.time()
        with self._lock:
            self.state_conn.execute(
                """
                INSERT INTO pages (
                    batch_id, person_id, rel_path, abs_path, file_bytes, sha256,
                    width, height, rotation_deg, is_blank, blank_reason, is_duplicate,
                    thumb_rel_path, stage_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_id, rel_path) DO UPDATE SET
                    abs_path = excluded.abs_path,
                    file_bytes = excluded.file_bytes,
                    sha256 = COALESCE(excluded.sha256, pages.sha256),
                    width = CASE WHEN excluded.width > 0 THEN excluded.width ELSE pages.width END,
                    height = CASE WHEN excluded.height > 0 THEN excluded.height ELSE pages.height END,
                    rotation_deg = CASE WHEN pages.manual_lock > 0 THEN pages.rotation_deg ELSE excluded.rotation_deg END,
                    is_blank = excluded.is_blank,
                    blank_reason = excluded.blank_reason,
                    is_duplicate = excluded.is_duplicate,
                    thumb_rel_path = COALESCE(excluded.thumb_rel_path, pages.thumb_rel_path),
                    stage_status = excluded.stage_status,
                    updated_at = excluded.updated_at
                """,
                (
                    self.batch_id,
                    person_id,
                    rel_path,
                    abs_path,
                    int(file_bytes),
                    sha256,
                    int(width),
                    int(height),
                    int(rotation_deg),
                    1 if is_blank else 0,
                    blank_reason,
                    1 if is_duplicate else 0,
                    thumb_rel_path,
                    stage_status,
                    now,
                ),
            )
            pid = int(
                self.state_conn.execute(
                    "SELECT page_id FROM pages WHERE batch_id = ? AND rel_path = ?",
                    (self.batch_id, rel_path),
                ).fetchone()[0]
            )
            self.state_conn.commit()
            return pid

    def save_page_ocr(
        self,
        *,
        page_id: int,
        ocr_ms: float,
        meta: dict[str, Any],
        blob_payload: dict[str, Any],
        stage_status: str = "ocred",
    ) -> tuple[int, int]:
        now = time.time()
        raw_bytes = json.dumps(blob_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        cmp_bytes = zlib.compress(raw_bytes, level=6)
        preview = str(meta.get("full_text_preview") or "")[:200]
        with self._lock:
            self.state_conn.execute(
                """
                UPDATE pages SET
                    has_red_seal = ?, red_seal_ratio = ?, avg_conf = ?, low_conf_ratio = ?,
                    char_count = ?, line_count = ?, merged_title = ?, corner_badges_json = ?,
                    header_text = ?, footer_text = ?, explicit_page_no = ?, explicit_page_total = ?,
                    detected_names_json = ?, is_foreign = ?, foreign_reason = ?,
                    date_candidates_json = ?, table_cols_json = ?, preview_200 = ?,
                    ocr_ms = ?, stage_status = ?, updated_at = ?
                WHERE page_id = ?
                """,
                (
                    1 if meta.get("has_red_seal") else 0,
                    float(meta.get("red_seal_ratio", 0.0)),
                    float(meta.get("avg_conf", 0.0)),
                    float(meta.get("low_conf_ratio", 0.0)),
                    int(meta.get("char_count", 0)),
                    int(meta.get("line_count", 0)),
                    meta.get("merged_title"),
                    _jdump(meta.get("corner_badges", [])),
                    str(meta.get("header_text", ""))[:300],
                    str(meta.get("footer_text", ""))[:300],
                    meta.get("explicit_page_no"),
                    meta.get("explicit_page_total"),
                    _jdump(meta.get("detected_names", [])),
                    1 if meta.get("name_conflict") else 0,
                    meta.get("name_conflict_reason"),
                    _jdump(meta.get("date_candidates", [])),
                    _jdump(meta.get("table_cols", [])),
                    preview,
                    float(ocr_ms),
                    stage_status,
                    now,
                    int(page_id),
                ),
            )
            self.state_conn.commit()
            self.blob_conn.execute(
                """
                INSERT OR REPLACE INTO ocr_blobs (page_id, codec, raw_bytes, compressed_bytes, payload, updated_at)
                VALUES (?, 'zlib', ?, ?, ?, ?)
                """,
                (int(page_id), len(raw_bytes), len(cmp_bytes), cmp_bytes, now),
            )
            self.blob_conn.commit()
        return len(raw_bytes), len(cmp_bytes)

    def load_ocr_blob(self, page_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self.blob_conn.execute(
                "SELECT codec, payload FROM ocr_blobs WHERE page_id = ?", (int(page_id),)
            ).fetchone()
        if not row:
            return None
        buf = row["payload"]
        if row["codec"] == "zlib":
            buf = zlib.decompress(buf)
        return json.loads(buf.decode("utf-8"))

    def load_page_full_text(self, page_id: int) -> str:
        blob = self.load_ocr_blob(page_id)
        if blob and blob.get("lines"):
            return "\n".join(str(ln.get("text", "")) for ln in blob["lines"])
        return ""

    def save_page_embeddings(self, page_ids: list[int], vectors: np.ndarray) -> None:
        now = time.time()
        f16 = np.asarray(vectors, dtype=np.float16)
        with self._lock:
            for pid, vec in zip(page_ids, f16):
                self.blob_conn.execute(
                    """
                    INSERT OR REPLACE INTO page_embeddings (page_id, dim, dtype, vector, updated_at)
                    VALUES (?, ?, 'float16', ?, ?)
                    """,
                    (int(pid), int(vec.shape[0]), vec.tobytes(), now),
                )
            self.blob_conn.commit()

    def load_page_embeddings(self, page_ids: list[int]) -> dict[int, np.ndarray]:
        if not page_ids:
            return {}
        out: dict[int, np.ndarray] = {}
        with self._lock:
            placeholders = ",".join("?" for _ in page_ids)
            rows = self.blob_conn.execute(
                f"SELECT page_id, dim, vector FROM page_embeddings WHERE page_id IN ({placeholders})",
                [int(p) for p in page_ids],
            ).fetchall()
        for r in rows:
            arr = np.frombuffer(r["vector"], dtype=np.float16).astype(np.float32)
            if arr.size == int(r["dim"]):
                out[int(r["page_id"])] = arr
        return out

    def get_page(self, page_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self.state_conn.execute(
                "SELECT * FROM pages WHERE page_id = ?", (int(page_id),)
            ).fetchone()
        return self._hydrate_page(row) if row else None

    def list_pages(
        self,
        *,
        person_id: Optional[str] = None,
        stage_status: Optional[str] = None,
        include_blank: bool = True,
    ) -> list[dict[str, Any]]:
        clauses = ["batch_id = ?"]
        params: list[Any] = [self.batch_id]
        if person_id:
            clauses.append("person_id = ?")
            params.append(person_id)
        if stage_status:
            clauses.append("stage_status = ?")
            params.append(stage_status)
        if not include_blank:
            clauses.append("is_blank = 0")
        with self._lock:
            rows = self.state_conn.execute(
                f"SELECT * FROM pages WHERE {' AND '.join(clauses)} ORDER BY person_id, rel_path",
                params,
            ).fetchall()
        return [self._hydrate_page(r) for r in rows]

    @staticmethod
    def _hydrate_page(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_blank"] = bool(d.get("is_blank"))
        d["is_duplicate"] = bool(d.get("is_duplicate"))
        d["has_red_seal"] = bool(d.get("has_red_seal"))
        d["is_foreign"] = bool(d.get("is_foreign"))
        d["foreign_confirmed"] = bool(d.get("foreign_confirmed"))
        d["manual_lock"] = bool(d.get("manual_lock"))
        d["corner_badges"] = _jload(d.get("corner_badges_json"), [])
        d["detected_names"] = _jload(d.get("detected_names_json"), [])
        d["date_candidates"] = _jload(d.get("date_candidates_json"), [])
        d["table_cols"] = _jload(d.get("table_cols_json"), [])
        return d

    def update_page_rotation(self, page_id: int, rotation_deg: int) -> None:
        deg = int(rotation_deg) % 360
        if deg not in (0, 90, 180, 270):
            raise ValueError(f"非法旋转角度: {rotation_deg}")
        with self._lock:
            self.state_conn.execute(
                "UPDATE pages SET rotation_deg = ?, updated_at = ? WHERE page_id = ?",
                (deg, time.time(), int(page_id)),
            )
            self.state_conn.commit()

    def confirm_foreign_page(self, page_id: int, confirmed: bool = True) -> None:
        with self._lock:
            row = self.state_conn.execute(
                "SELECT person_id FROM pages WHERE page_id = ?", (int(page_id),)
            ).fetchone()
            self.state_conn.execute(
                "UPDATE pages SET foreign_confirmed = ?, updated_at = ? WHERE page_id = ?",
                (1 if confirmed else 0, time.time(), int(page_id)),
            )
            self.state_conn.commit()
        if row:
            self.refresh_person_stats(str(row["person_id"]))

    def set_person_foreign_flags(
        self,
        person_id: str,
        *,
        dominant_name: Optional[str],
        whole_folder_mismatch: bool,
        page_reasons: dict[int, str],
    ) -> None:
        now = time.time()
        with self._lock:
            self.state_conn.execute(
                "UPDATE persons SET dominant_name = ?, whole_folder_mismatch = ?, updated_at = ? WHERE person_id = ?",
                (dominant_name, 1 if whole_folder_mismatch else 0, now, person_id),
            )
            self.state_conn.execute(
                "UPDATE pages SET is_foreign = 0, foreign_reason = NULL WHERE person_id = ? AND foreign_confirmed = 0",
                (person_id,),
            )
            for pid, reason in page_reasons.items():
                self.state_conn.execute(
                    "UPDATE pages SET is_foreign = 1, foreign_reason = ?, updated_at = ? WHERE page_id = ?",
                    (reason, now, int(pid)),
                )
            self.state_conn.commit()
        self.refresh_person_stats(person_id)

    # ------------------------------------------------------------------
    # Materials & MaterialPages (支持拆份、合份、拖拽、锁定保护、剔除隔离池)
    # ------------------------------------------------------------------
    def replace_person_materials(
        self,
        person_id: str,
        materials_spec: list[dict[str, Any]],
        *,
        respect_manual_lock: bool = True,
    ) -> None:
        """批量写入某人聚份结果（保护 manual_lock=True 的材料不被覆盖）。"""
        now = time.time()
        with self._lock:
            locked_page_ids: set[int] = set()
            if respect_manual_lock:
                rows = self.state_conn.execute(
                    """
                    SELECT mp.page_id FROM material_pages mp
                    JOIN materials m ON m.material_id = mp.material_id
                    WHERE m.person_id = ? AND m.manual_lock = 1
                    """,
                    (person_id,),
                ).fetchall()
                locked_page_ids = {int(r["page_id"]) for r in rows}
                # 仅删除未锁定的材料
                self.state_conn.execute(
                    "DELETE FROM materials WHERE person_id = ? AND manual_lock = 0", (person_id,)
                )
            else:
                self.state_conn.execute("DELETE FROM materials WHERE person_id = ?", (person_id,))

            for idx, spec in enumerate(materials_spec):
                pids = [int(p) for p in spec.get("page_ids", []) if int(p) not in locked_page_ids]
                if not pids:
                    continue
                mid = str(spec.get("material_id") or f"m_{uuid.uuid4().hex[:12]}")
                self.state_conn.execute(
                    """
                    INSERT OR REPLACE INTO materials (
                        material_id, batch_id, person_id, cluster_id, sort_seq, archive_code,
                        category_no, sub_category, is_excluded, exclude_reason, standard_title,
                        document_date, date_candidates_json, person_name_detected, name_conflict,
                        confidence, ambiguous_reason, source_stage, needs_review, follow_status,
                        manual_lock, lock_level, order_source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        self.batch_id,
                        person_id,
                        spec.get("cluster_id"),
                        int(spec.get("sort_seq", idx)),
                        spec.get("archive_code"),
                        str(spec["category_no"]) if spec.get("category_no") is not None else None,
                        spec.get("sub_category"),
                        1 if spec.get("is_excluded") else 0,
                        spec.get("exclude_reason"),
                        str(spec.get("standard_title") or "未命名材料"),
                        spec.get("document_date"),
                        _jdump(spec.get("date_candidates", [])),
                        spec.get("person_name_detected"),
                        1 if spec.get("name_conflict") else 0,
                        float(spec.get("confidence", 0.0)),
                        spec.get("ambiguous_reason"),
                        str(spec.get("source_stage") or "rules"),
                        1 if spec.get("needs_review") else 0,
                        str(spec.get("follow_status") or "none"),
                        1 if spec.get("manual_lock") else 0,
                        str(spec.get("lock_level") or "none"),
                        str(spec.get("order_source") or "l1"),
                        now,
                    ),
                )
                for p_pos, pid in enumerate(pids, start=1):
                    self.state_conn.execute(
                        "INSERT OR REPLACE INTO material_pages (material_id, page_id, page_in_doc) VALUES (?, ?, ?)",
                        (mid, pid, p_pos),
                    )
            self.state_conn.commit()
        self.refresh_person_stats(person_id)

    def _hydrate_material(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_excluded"] = bool(d.get("is_excluded"))
        d["name_conflict"] = bool(d.get("name_conflict"))
        d["needs_review"] = bool(d.get("needs_review"))
        d["manual_lock"] = bool(d.get("manual_lock"))
        d["date_candidates"] = _jload(d.get("date_candidates_json"), [])
        return d

    def list_materials(
        self,
        *,
        person_id: Optional[str] = None,
        include_excluded: bool = True,
        with_pages: bool = True,
    ) -> list[dict[str, Any]]:
        clauses = ["batch_id = ?"]
        params: list[Any] = [self.batch_id]
        if person_id:
            clauses.append("person_id = ?")
            params.append(person_id)
        if not include_excluded:
            clauses.append("is_excluded = 0")
        with self._lock:
            rows = self.state_conn.execute(
                f"SELECT * FROM materials WHERE {' AND '.join(clauses)} ORDER BY person_id, is_excluded, sort_seq, archive_code",
                params,
            ).fetchall()
            mats = [self._hydrate_material(r) for r in rows]
            if with_pages and mats:
                for m in mats:
                    prows = self.state_conn.execute(
                        """
                        SELECT p.*, mp.page_in_doc FROM material_pages mp
                        JOIN pages p ON p.page_id = mp.page_id
                        WHERE mp.material_id = ?
                        ORDER BY mp.page_in_doc ASC
                        """,
                        (m["material_id"],),
                    ).fetchall()
                    m["pages"] = [self._hydrate_page(pr) for pr in prows]
                    m["page_ids"] = [pg["page_id"] for pg in m["pages"]]
        return mats

    def get_material(self, material_id: str, with_pages: bool = True) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self.state_conn.execute(
                "SELECT * FROM materials WHERE material_id = ?", (material_id,)
            ).fetchone()
            if not row:
                return None
            m = self._hydrate_material(row)
            if with_pages:
                prows = self.state_conn.execute(
                    """
                    SELECT p.*, mp.page_in_doc FROM material_pages mp
                    JOIN pages p ON p.page_id = mp.page_id
                    WHERE mp.material_id = ?
                    ORDER BY mp.page_in_doc ASC
                    """,
                    (material_id,),
                ).fetchall()
                m["pages"] = [self._hydrate_page(pr) for pr in prows]
                m["page_ids"] = [pg["page_id"] for pg in m["pages"]]
            return m

    def update_material(self, material_id: str, updates: dict[str, Any], *, actor: str = "user") -> Optional[dict[str, Any]]:
        before = self.get_material(material_id, with_pages=False)
        if not before:
            return None
        allowed = {
            "sort_seq", "archive_code", "category_no", "sub_category", "is_excluded",
            "exclude_reason", "standard_title", "document_date", "needs_review",
            "follow_status", "manual_lock", "lock_level", "source_stage",
            "confidence", "ambiguous_reason", "date_candidates_json",
        }
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [time.time()]
        for k, v in updates.items():
            if k == "date_candidates":
                sets.append("date_candidates_json = ?")
                params.append(_jdump(v))
                continue
            if k not in allowed:
                continue
            if k in ("is_excluded", "needs_review", "manual_lock"):
                sets.append(f"{k} = ?")
                params.append(1 if v else 0)
            elif k == "category_no" and v is not None:
                sets.append("category_no = ?")
                params.append(str(v))
            else:
                sets.append(f"{k} = ?")
                params.append(v)
        params.append(material_id)
        with self._lock:
            self.state_conn.execute(
                f"UPDATE materials SET {', '.join(sets)} WHERE material_id = ?", params
            )
            self.state_conn.commit()
        after = self.get_material(material_id, with_pages=False)
        self.log_audit(
            target_type="material",
            target_id=material_id,
            person_id=before["person_id"],
            action="update",
            actor=actor,
            before=before,
            after=after,
        )
        self.refresh_person_stats(before["person_id"])
        return self.get_material(material_id, with_pages=True)

    def split_material(self, material_id: str, split_at_page_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """在指定页（作为新份第 1 页）将材料拆成两份。"""
        mat = self.get_material(material_id, with_pages=True)
        if not mat:
            raise ValueError(f"未找到材料: {material_id}")
        pids = mat["page_ids"]
        if split_at_page_id not in pids or pids.index(split_at_page_id) == 0:
            raise ValueError("拆分点必须是材料中第 2 页及以后的页")
        cut = pids.index(split_at_page_id)
        left_pids = pids[:cut]
        right_pids = pids[cut:]
        new_mid = f"m_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._lock:
            self.state_conn.execute("DELETE FROM material_pages WHERE material_id = ?", (material_id,))
            for pos, pid in enumerate(left_pids, start=1):
                self.state_conn.execute(
                    "INSERT INTO material_pages (material_id, page_id, page_in_doc) VALUES (?, ?, ?)",
                    (material_id, pid, pos),
                )
            self.state_conn.execute(
                """
                INSERT INTO materials (
                    material_id, batch_id, person_id, sort_seq, category_no, sub_category,
                    is_excluded, standard_title, document_date, source_stage, needs_review,
                    manual_lock, lock_level, order_source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', 1, 1, 'yellow', 'manual_split', ?)
                """,
                (
                    new_mid,
                    self.batch_id,
                    mat["person_id"],
                    int(mat["sort_seq"]) + 1,
                    mat["category_no"],
                    mat["sub_category"],
                    1 if mat["is_excluded"] else 0,
                    f"{mat['standard_title']}（拆分）",
                    mat["document_date"],
                    now,
                ),
            )
            for pos, pid in enumerate(right_pids, start=1):
                self.state_conn.execute(
                    "INSERT INTO material_pages (material_id, page_id, page_in_doc) VALUES (?, ?, ?)",
                    (new_mid, pid, pos),
                )
            self.state_conn.commit()
        self.log_audit(
            target_type="material",
            target_id=material_id,
            person_id=mat["person_id"],
            action="split",
            before={"page_ids": pids},
            after={"left": left_pids, "right": right_pids, "new_material_id": new_mid},
        )
        self.refresh_person_stats(mat["person_id"])
        return self.get_material(material_id) or {}, self.get_material(new_mid) or {}

    def merge_materials(self, material_ids: list[str]) -> dict[str, Any]:
        """将同人多份材料合并为第 1 份（保留其顺序）。"""
        if len(material_ids) < 2:
            raise ValueError("至少需要选择 2 份材料进行合并")
        mats = [self.get_material(mid, with_pages=True) for mid in material_ids]
        if any(m is None for m in mats):
            raise ValueError("存在无效材料 ID")
        person_ids = {m["person_id"] for m in mats if m}
        if len(person_ids) != 1:
            raise ValueError("禁止跨人合并材料（业务红线）")
        target = mats[0]
        assert target is not None
        merged_pids: list[int] = []
        for m in mats:
            assert m is not None
            merged_pids.extend(m["page_ids"])
        with self._lock:
            self.state_conn.execute("DELETE FROM material_pages WHERE material_id = ?", (target["material_id"],))
            for mid in material_ids[1:]:
                self.state_conn.execute("DELETE FROM materials WHERE material_id = ?", (mid,))
            for pos, pid in enumerate(merged_pids, start=1):
                self.state_conn.execute(
                    "INSERT INTO material_pages (material_id, page_id, page_in_doc) VALUES (?, ?, ?)",
                    (target["material_id"], pid, pos),
                )
            self.state_conn.execute(
                "UPDATE materials SET manual_lock = 1, lock_level = 'yellow', source_stage = 'manual', updated_at = ? WHERE material_id = ?",
                (time.time(), target["material_id"]),
            )
            self.state_conn.commit()
        self.log_audit(
            target_type="material",
            target_id=target["material_id"],
            person_id=target["person_id"],
            action="merge",
            before={"material_ids": material_ids},
            after={"merged_page_ids": merged_pids},
        )
        self.refresh_person_stats(target["person_id"])
        return self.get_material(target["material_id"]) or {}

    def reorder_material_pages(self, material_id: str, ordered_page_ids: list[int]) -> dict[str, Any]:
        mat = self.get_material(material_id, with_pages=True)
        if not mat:
            raise ValueError(f"未找到材料: {material_id}")
        if set(ordered_page_ids) != set(mat["page_ids"]):
            raise ValueError("页序列表与该材料现有页面集合不一致")
        with self._lock:
            for pos, pid in enumerate(ordered_page_ids, start=1):
                self.state_conn.execute(
                    "UPDATE material_pages SET page_in_doc = ? WHERE material_id = ? AND page_id = ?",
                    (pos, material_id, int(pid)),
                )
            self.state_conn.execute(
                "UPDATE materials SET manual_lock = 1, lock_level = 'yellow', order_source = 'manual', updated_at = ? WHERE material_id = ?",
                (time.time(), material_id),
            )
            self.state_conn.commit()
        self.log_audit(
            target_type="material",
            target_id=material_id,
            person_id=mat["person_id"],
            action="reorder_pages",
            before={"page_ids": mat["page_ids"]},
            after={"page_ids": ordered_page_ids},
        )
        return self.get_material(material_id) or {}

    def move_pages_to_material(self, page_ids: list[int], target_material_id: str) -> dict[str, Any]:
        """跨份拖拽移动一或多页到同人目标材料（源份为空时自动清理）。"""
        target = self.get_material(target_material_id, with_pages=True)
        if not target:
            raise ValueError(f"未找到目标材料: {target_material_id}")
        pids = [int(p) for p in page_ids]
        with self._lock:
            # 校验同人红线
            for pid in pids:
                pg = self.state_conn.execute("SELECT person_id FROM pages WHERE page_id = ?", (pid,)).fetchone()
                if not pg or str(pg["person_id"]) != target["person_id"]:
                    raise ValueError("禁止跨人移动页面（业务红线）")
            touched_mats = set()
            for pid in pids:
                rows = self.state_conn.execute(
                    "SELECT material_id FROM material_pages WHERE page_id = ?", (pid,)
                ).fetchall()
                for r in rows:
                    touched_mats.add(str(r["material_id"]))
                self.state_conn.execute("DELETE FROM material_pages WHERE page_id = ?", (pid,))
            new_pids = list(target["page_ids"]) + [p for p in pids if p not in target["page_ids"]]
            self.state_conn.execute("DELETE FROM material_pages WHERE material_id = ?", (target_material_id,))
            for pos, pid in enumerate(new_pids, start=1):
                self.state_conn.execute(
                    "INSERT INTO material_pages (material_id, page_id, page_in_doc) VALUES (?, ?, ?)",
                    (target_material_id, pid, pos),
                )
            # 清理空源材料
            for smid in touched_mats:
                if smid == target_material_id:
                    continue
                cnt = int(
                    self.state_conn.execute(
                        "SELECT COUNT(*) FROM material_pages WHERE material_id = ?", (smid,)
                    ).fetchone()[0]
                )
                if cnt == 0:
                    self.state_conn.execute("DELETE FROM materials WHERE material_id = ?", (smid,))
                else:
                    rem = [
                        int(r["page_id"])
                        for r in self.state_conn.execute(
                            "SELECT page_id FROM material_pages WHERE material_id = ? ORDER BY page_in_doc", (smid,)
                        ).fetchall()
                    ]
                    self.state_conn.execute("DELETE FROM material_pages WHERE material_id = ?", (smid,))
                    for pos, pid in enumerate(rem, start=1):
                        self.state_conn.execute(
                            "INSERT INTO material_pages (material_id, page_id, page_in_doc) VALUES (?, ?, ?)",
                            (smid, pid, pos),
                        )
            self.state_conn.execute(
                "UPDATE materials SET manual_lock = 1, lock_level = 'yellow', updated_at = ? WHERE material_id = ?",
                (time.time(), target_material_id),
            )
            self.state_conn.commit()
        self.refresh_person_stats(target["person_id"])
        return self.get_material(target_material_id) or {}

    # ------------------------------------------------------------------
    # Similar Clusters（相似异常簇批确认）
    # ------------------------------------------------------------------
    def replace_similar_clusters(self, clusters_spec: list[dict[str, Any]]) -> None:
        now = time.time()
        with self._lock:
            self.state_conn.execute(
                "DELETE FROM clusters WHERE batch_id = ? AND kind = 'similar_review'", (self.batch_id,)
            )
            for c in clusters_spec:
                cid = str(c.get("cluster_id") or f"cl_{uuid.uuid4().hex[:10]}")
                self.state_conn.execute(
                    """
                    INSERT INTO clusters (
                        cluster_id, batch_id, kind, label_hint, rep_material_id, rep_page_id,
                        member_count, member_ids_json, avg_similarity, status, updated_at
                    ) VALUES (?, ?, 'similar_review', ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        cid,
                        self.batch_id,
                        c.get("label_hint"),
                        c.get("rep_material_id"),
                        c.get("rep_page_id"),
                        len(c.get("member_ids", [])),
                        _jdump(c.get("member_ids", [])),
                        float(c.get("avg_similarity", 0.0)),
                        now,
                    ),
                )
            self.state_conn.commit()

    def list_similar_clusters(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        clauses = ["batch_id = ?", "kind = 'similar_review'"]
        params: list[Any] = [self.batch_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        with self._lock:
            rows = self.state_conn.execute(
                f"SELECT * FROM clusters WHERE {' AND '.join(clauses)} ORDER BY member_count DESC",
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["member_ids"] = _jload(d.get("member_ids_json"), [])
            out.append(d)
        return out

    def mark_cluster_status(self, cluster_id: str, status: str) -> None:
        with self._lock:
            self.state_conn.execute(
                "UPDATE clusters SET status = ?, updated_at = ? WHERE cluster_id = ?",
                (status, time.time(), cluster_id),
            )
            self.state_conn.commit()

    def get_batch_summary_stats(self) -> dict[str, Any]:
        with self._lock:
            p = self.state_conn.execute(
                """
                SELECT
                    COUNT(*) AS person_count,
                    SUM(CASE WHEN (foreign_count > 0 AND foreign_confirmed = 0) OR whole_folder_mismatch = 1 THEN 1 ELSE 0 END) AS unconfirmed_foreign_persons
                FROM persons WHERE batch_id = ?
                """,
                (self.batch_id,),
            ).fetchone()
            pg = self.state_conn.execute(
                """
                SELECT
                    COUNT(*) AS page_count,
                    SUM(CASE WHEN is_blank = 1 THEN 1 ELSE 0 END) AS blank_count,
                    SUM(CASE WHEN is_foreign = 1 THEN 1 ELSE 0 END) AS foreign_page_count,
                    SUM(CASE WHEN is_foreign = 1 AND foreign_confirmed = 0 THEN 1 ELSE 0 END) AS unconfirmed_foreign_pages,
                    SUM(CASE WHEN stage_status = 'vlm_queued' THEN 1 ELSE 0 END) AS vlm_queued_count
                FROM pages WHERE batch_id = ?
                """,
                (self.batch_id,),
            ).fetchone()
            mt = self.state_conn.execute(
                """
                SELECT
                    COUNT(*) AS material_count,
                    SUM(CASE WHEN is_excluded = 1 THEN 1 ELSE 0 END) AS excluded_count,
                    SUM(CASE WHEN needs_review = 1 AND is_excluded = 0 THEN 1 ELSE 0 END) AS needs_review_count,
                    SUM(CASE WHEN source_stage = 'fastpath' THEN 1 ELSE 0 END) AS fastpath_count,
                    SUM(CASE WHEN source_stage = 'llm_qwen3' THEN 1 ELSE 0 END) AS llm_count,
                    SUM(CASE WHEN manual_lock = 1 THEN 1 ELSE 0 END) AS locked_count
                FROM materials WHERE batch_id = ?
                """,
                (self.batch_id,),
            ).fetchone()
        return {
            "person_count": int(p["person_count"] or 0),
            "unconfirmed_foreign_persons": int(p["unconfirmed_foreign_persons"] or 0),
            "page_count": int(pg["page_count"] or 0),
            "blank_count": int(pg["blank_count"] or 0),
            "foreign_page_count": int(pg["foreign_page_count"] or 0),
            "unconfirmed_foreign_pages": int(pg["unconfirmed_foreign_pages"] or 0),
            "vlm_queued_count": int(pg["vlm_queued_count"] or 0),
            "material_count": int(mt["material_count"] or 0),
            "excluded_count": int(mt["excluded_count"] or 0),
            "needs_review_count": int(mt["needs_review_count"] or 0),
            "fastpath_count": int(mt["fastpath_count"] or 0),
            "llm_count": int(mt["llm_count"] or 0),
            "locked_count": int(mt["locked_count"] or 0),
        }

    def has_unconfirmed_foreign(self) -> tuple[bool, int]:
        stats = self.get_batch_summary_stats()
        cnt = stats["unconfirmed_foreign_pages"]
        return cnt > 0, cnt

    def clear_person_mismatch_if_resolved(self, person_id: str) -> None:
        """若该人员已无未确认异人页，自动解除整卷错名阻断标记。"""
        with self._lock:
            row = self.state_conn.execute(
                """
                SELECT
                    SUM(CASE WHEN is_foreign = 1 AND foreign_confirmed = 0 THEN 1 ELSE 0 END) AS unconf,
                    SUM(CASE WHEN is_foreign = 1 THEN 1 ELSE 0 END) AS total_f
                FROM pages WHERE person_id = ?
                """,
                (person_id,),
            ).fetchone()
            unconf = int(row["unconf"] or 0) if row else 0
            total_f = int(row["total_f"] or 0) if row else 0
            if unconf == 0:
                self.state_conn.execute(
                    """
                    UPDATE persons SET
                        whole_folder_mismatch = 0,
                        foreign_confirmed = ?,
                        updated_at = ?
                    WHERE person_id = ?
                    """,
                    (1 if total_f > 0 else 0, time.time(), person_id),
                )
                self.state_conn.commit()
        self.refresh_person_stats(person_id)

    def _split_out_pages_for_transfer(self, material_id: str, transfer_pids: list[int]) -> list[str]:
        """将材料中的部分页拆成独立单页/子份材料以便转移（仅修改 state.db）。"""
        mat = self.get_material(material_id, with_pages=True)
        if not mat:
            return []
        all_pids = [int(p) for p in mat["page_ids"]]
        tset = set(int(p) for p in transfer_pids)
        move_pids = [p for p in all_pids if p in tset]
        keep_pids = [p for p in all_pids if p not in tset]
        if not move_pids:
            return []
        if not keep_pids:
            return [material_id]

        now = time.time()
        new_mid = f"m_{uuid.uuid4().hex[:12]}"
        with self._lock:
            self.state_conn.execute("DELETE FROM material_pages WHERE material_id = ?", (material_id,))
            for pos, pid in enumerate(keep_pids, start=1):
                self.state_conn.execute(
                    "INSERT INTO material_pages (material_id, page_id, page_in_doc) VALUES (?, ?, ?)",
                    (material_id, pid, pos),
                )
            self.state_conn.execute(
                """
                INSERT INTO materials (
                    material_id, batch_id, person_id, sort_seq, category_no, sub_category,
                    is_excluded, exclude_reason, standard_title, document_date,
                    date_candidates_json, person_name_detected, name_conflict,
                    confidence, ambiguous_reason, source_stage, needs_review,
                    follow_status, manual_lock, lock_level, order_source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?, 1, 'yellow', 'manual_transfer_split', ?)
                """,
                (
                    new_mid,
                    self.batch_id,
                    mat["person_id"],
                    int(mat["sort_seq"]) + 1,
                    mat["category_no"],
                    mat["sub_category"],
                    1 if mat["is_excluded"] else 0,
                    mat.get("exclude_reason"),
                    mat.get("standard_title") or "转入材料",
                    mat.get("document_date"),
                    _jdump(mat.get("date_candidates") or []),
                    mat.get("person_name_detected"),
                    1 if mat.get("name_conflict") else 0,
                    float(mat.get("confidence") or 0.0),
                    mat.get("ambiguous_reason"),
                    1 if mat.get("needs_review") else 0,
                    str(mat.get("follow_status") or "none"),
                    now,
                ),
            )
            for pos, pid in enumerate(move_pids, start=1):
                self.state_conn.execute(
                    "INSERT INTO material_pages (material_id, page_id, page_in_doc) VALUES (?, ?, ?)",
                    (new_mid, pid, pos),
                )
            self.state_conn.commit()
        return [new_mid]

    def _recompute_person_codes_preserving_lock(self, person_id: str) -> None:
        from .rules_engine import RulesEngineV2

        rules = RulesEngineV2()
        mats = self.list_materials(person_id=person_id, include_excluded=True, with_pages=False)
        if not mats:
            return
        sorted_mats = rules.sort_and_assign_codes(mats)
        now = time.time()
        with self._lock:
            for m in sorted_mats:
                if m.get("manual_lock"):
                    self.state_conn.execute(
                        "UPDATE materials SET sort_seq = ?, updated_at = ? WHERE material_id = ?",
                        (int(m["sort_seq"]), now, m["material_id"]),
                    )
                else:
                    self.state_conn.execute(
                        "UPDATE materials SET sort_seq = ?, archive_code = ?, updated_at = ? WHERE material_id = ?",
                        (int(m["sort_seq"]), m.get("archive_code"), now, m["material_id"]),
                    )
            self.state_conn.commit()

    def transfer_to_person(
        self,
        source_person_id: str,
        target_person_id: str,
        *,
        material_id: Optional[str] = None,
        page_id: Optional[int] = None,
        transfer_all_foreign: bool = False,
    ) -> dict[str, Any]:
        """仅在 state.db 逻辑划转单页/单份或全部异人页至同批次另一人员（绝不改动物理原图）。"""
        if source_person_id == target_person_id:
            raise ValueError("源人员与目标人员不能相同")
        src_person = self.get_person(source_person_id)
        dst_person = self.get_person(target_person_id)
        if not src_person or src_person["batch_id"] != self.batch_id:
            raise ValueError(f"未找到源人员: {source_person_id}")
        if not dst_person or dst_person["batch_id"] != self.batch_id:
            raise ValueError(f"未找到目标人员: {target_person_id}")

        target_expected = str(dst_person.get("expected_name") or "").strip()
        src_expected = str(src_person.get("expected_name") or "").strip()

        moved_mat_ids: list[str] = []
        moved_page_ids: list[int] = []

        if transfer_all_foreign:
            src_mats = self.list_materials(person_id=source_person_id, include_excluded=True, with_pages=True)
            covered_pids: set[int] = set()
            for m in src_mats:
                pgs = m.get("pages") or []
                for pg in pgs:
                    covered_pids.add(int(pg["page_id"]))
                foreign_pids = [int(pg["page_id"]) for pg in pgs if pg.get("is_foreign")]
                if not foreign_pids:
                    continue
                if len(foreign_pids) == len(pgs):
                    moved_mat_ids.append(m["material_id"])
                    moved_page_ids.extend(foreign_pids)
                else:
                    split_mids = self._split_out_pages_for_transfer(m["material_id"], foreign_pids)
                    moved_mat_ids.extend(split_mids)
                    moved_page_ids.extend(foreign_pids)
            # 未归入任何材料的孤立异人页也一并划转
            all_src_pages = self.list_pages(person_id=source_person_id, include_blank=True)
            for pg in all_src_pages:
                pid_i = int(pg["page_id"])
                if pg.get("is_foreign") and pid_i not in covered_pids and pid_i not in moved_page_ids:
                    moved_page_ids.append(pid_i)
        elif page_id is not None:
            pid_i = int(page_id)
            pg = self.get_page(pid_i)
            if not pg or pg["person_id"] != source_person_id:
                raise ValueError(f"页面 {pid_i} 不属于源人员 {source_person_id}")
            owner_mid = material_id
            if not owner_mid:
                with self._lock:
                    r = self.state_conn.execute(
                        "SELECT material_id FROM material_pages WHERE page_id = ? LIMIT 1", (pid_i,)
                    ).fetchone()
                    owner_mid = str(r["material_id"]) if r else None
            if owner_mid:
                owner = self.get_material(owner_mid, with_pages=True)
                if owner and owner["person_id"] == source_person_id and pid_i in [int(x) for x in owner["page_ids"]]:
                    if len(owner["page_ids"]) > 1:
                        moved_mat_ids.extend(self._split_out_pages_for_transfer(owner_mid, [pid_i]))
                    else:
                        moved_mat_ids.append(owner_mid)
            moved_page_ids.append(pid_i)
        elif material_id:
            mat = self.get_material(material_id, with_pages=True)
            if not mat or mat["person_id"] != source_person_id:
                raise ValueError(f"材料 {material_id} 不属于源人员 {source_person_id}")
            moved_mat_ids.append(material_id)
            moved_page_ids.extend(int(p) for p in mat.get("page_ids", []))
        else:
            raise ValueError("必须指定 material_id、page_id 或 transfer_all_foreign=True")

        moved_mat_ids = list(dict.fromkeys(moved_mat_ids))
        moved_page_ids = list(dict.fromkeys(moved_page_ids))
        if not moved_page_ids and not moved_mat_ids:
            return {
                "ok": True,
                "transferred_materials": 0,
                "transferred_pages": 0,
                "source_person_id": source_person_id,
                "target_person_id": target_person_id,
                "message": "没有需要划转的页面或材料",
            }

        now = time.time()
        with self._lock:
            # 1. 更新页面归属并按目标人 expected_name 重判异人标记
            for pid_i in moved_page_ids:
                prow = self.state_conn.execute(
                    "SELECT detected_names_json FROM pages WHERE page_id = ?", (pid_i,)
                ).fetchone()
                det_names = _jload(prow["detected_names_json"], []) if prow else []
                det_names_str = [str(x).strip() for x in det_names if str(x).strip()]
                if target_expected and det_names_str and target_expected in det_names_str:
                    is_f, f_conf, f_reason = 0, 1, None
                elif not det_names_str:
                    is_f, f_conf, f_reason = 0, 1, None
                elif target_expected and target_expected not in det_names_str:
                    is_f = 1
                    f_conf = 0
                    f_reason = f"文件夹预期'{target_expected}'，主体栏检出 {det_names_str}"
                else:
                    is_f, f_conf, f_reason = 0, 1, None
                self.state_conn.execute(
                    """
                    UPDATE pages SET
                        person_id = ?,
                        is_foreign = ?,
                        foreign_confirmed = ?,
                        foreign_reason = ?,
                        updated_at = ?
                    WHERE page_id = ?
                    """,
                    (target_person_id, is_f, f_conf, f_reason, now, pid_i),
                )

            # 2. 更新材料归属与 name_conflict
            for mid in moved_mat_ids:
                frow = self.state_conn.execute(
                    """
                    SELECT SUM(CASE WHEN p.is_foreign = 1 THEN 1 ELSE 0 END) AS fc
                    FROM material_pages mp
                    JOIN pages p ON p.page_id = mp.page_id
                    WHERE mp.material_id = ?
                    """,
                    (mid,),
                ).fetchone()
                has_f = int((frow["fc"] if frow else 0) or 0) > 0
                self.state_conn.execute(
                    """
                    UPDATE materials SET
                        person_id = ?,
                        name_conflict = ?,
                        updated_at = ?
                    WHERE material_id = ?
                    """,
                    (target_person_id, 1 if has_f else 0, now, mid),
                )

            # 3. 同步更新原多页拆分后保留的源材料 name_conflict（若已无异人页）
            src_mat_rows = self.state_conn.execute(
                "SELECT material_id FROM materials WHERE person_id = ? AND name_conflict = 1",
                (source_person_id,),
            ).fetchall()
            for smr in src_mat_rows:
                smid = str(smr["material_id"])
                fc_row = self.state_conn.execute(
                    """
                    SELECT SUM(CASE WHEN p.is_foreign = 1 THEN 1 ELSE 0 END) AS fc
                    FROM material_pages mp
                    JOIN pages p ON p.page_id = mp.page_id
                    WHERE mp.material_id = ?
                    """,
                    (smid,),
                ).fetchone()
                if int((fc_row["fc"] if fc_row else 0) or 0) == 0:
                    self.state_conn.execute(
                        "UPDATE materials SET name_conflict = 0, updated_at = ? WHERE material_id = ?",
                        (now, smid),
                    )
            self.state_conn.commit()

        # 4. 双方重算规则编号（保护 manual_lock）
        self._recompute_person_codes_preserving_lock(source_person_id)
        self._recompute_person_codes_preserving_lock(target_person_id)

        # 5. 检查并刷新双方整卷错名标记与统计
        self.clear_person_mismatch_if_resolved(source_person_id)
        self.clear_person_mismatch_if_resolved(target_person_id)
        # 若源人员仍有未确认异人页，保留原状态；否则重新计算主导人名是否仍不符
        with self._lock:
            rem_pages = self.state_conn.execute(
                "SELECT is_foreign, foreign_confirmed FROM pages WHERE person_id = ?", (source_person_id,)
            ).fetchall()
            if not rem_pages:
                self.state_conn.execute(
                    "UPDATE persons SET whole_folder_mismatch = 0, dominant_name = NULL, updated_at = ? WHERE person_id = ?",
                    (time.time(), source_person_id),
                )
                self.state_conn.commit()
        self.refresh_person_stats(source_person_id)
        self.refresh_person_stats(target_person_id)

        msg = (
            f"已将 {len(moved_mat_ids)} 份 / {len(moved_page_ids)} 页从「{src_expected or src_person['folder_name']}」"
            f"逻辑划转至「{target_expected or dst_person['folder_name']}」（磁盘原图未改动）"
        )
        self.log_audit(
            target_type="material",
            target_id=",".join(moved_mat_ids[:5]),
            person_id=target_person_id,
            action="transfer_to_person",
            before={"source_person_id": source_person_id, "material_ids": moved_mat_ids, "page_ids": moved_page_ids},
            after={"target_person_id": target_person_id, "message": msg},
        )
        return {
            "ok": True,
            "transferred_materials": len(moved_mat_ids),
            "transferred_pages": len(moved_page_ids),
            "source_person_id": source_person_id,
            "target_person_id": target_person_id,
            "message": msg,
        }


# ==============================================================================
# 跨进程实时进度事件流（JSONL + 单调行号游标去重）
# ==============================================================================

_EV_THREAD_LOCK = threading.RLock()
_EV_FILE_NAME = "progress_events.jsonl"
_EV_LOCK_NAME = "progress_events.lock"


@contextmanager
def _progress_file_lock(logs_dir: Path) -> Iterator[None]:
    logs_dir.mkdir(parents=True, exist_ok=True)
    lock_path = logs_dir / _EV_LOCK_NAME
    with _EV_THREAD_LOCK:
        fp = open(lock_path, "a+b")
        try:
            if msvcrt is not None:
                deadline = time.time() + 5.0
                locked = False
                while time.time() < deadline:
                    try:
                        fp.seek(0)
                        msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        time.sleep(0.01)
                try:
                    yield
                finally:
                    if locked:
                        try:
                            fp.seek(0)
                            msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
            else:
                yield
        finally:
            fp.close()


def append_progress_event(
    logs_dir: Path,
    *,
    stage: str,
    message: str,
    level: str = "info",
    volume: str = "",
    file_name: str = "",
    done: Optional[int] = None,
    total: Optional[int] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """跨进程安全追加单条进度事件至 logs/progress_events.jsonl，赋予单调递增 1-based seq。"""
    ldir = Path(logs_dir)
    ev_path = ldir / _EV_FILE_NAME
    with _progress_file_lock(ldir):
        seq = 1
        if ev_path.is_file():
            with ev_path.open("rb") as rf:
                seq = sum(1 for ln in rf if ln.strip()) + 1
        event: dict[str, Any] = {
            "seq": seq,
            "ts": round(time.time(), 3),
            "level": level,
            "stage": str(stage or ""),
            "message": str(message or ""),
            "volume": str(volume or ""),
            "file_name": str(file_name or ""),
        }
        if done is not None:
            event["done"] = int(done)
        if total is not None:
            event["total"] = int(total)
        if extra:
            event["extra"] = extra
        line = json.dumps(event, ensure_ascii=False) + "\n"
        with ev_path.open("a", encoding="utf-8", newline="\n") as wf:
            wf.write(line)
            wf.flush()
    return event


def read_progress_events_since(
    logs_dir: Path,
    last_seq: int = 0,
    limit: int = 120,
) -> tuple[list[dict[str, Any]], int]:
    """读取 seq > last_seq 的增量事件，返回 (events, newest_seq)。

    当 last_seq == 0 时，最多返回最近 limit 条历史记录，便于前端首次连接/刷新回放。
    """
    ev_path = Path(logs_dir) / _EV_FILE_NAME
    if not ev_path.is_file():
        return [], max(0, int(last_seq))
    try:
        raw_lines = [ln for ln in ev_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except Exception:
        return [], max(0, int(last_seq))
    if not raw_lines:
        return [], max(0, int(last_seq))

    cursor = max(0, int(last_seq))
    max_seq = cursor
    items: list[dict[str, Any]] = []
    for idx, ln in enumerate(raw_lines, start=1):
        try:
            obj = json.loads(ln)
            if not isinstance(obj, dict):
                continue
        except Exception:
            continue
        seq = int(obj.get("seq") or idx)
        if seq < idx:
            seq = idx
        obj["seq"] = seq
        if seq > max_seq:
            max_seq = seq
        if seq > cursor:
            items.append(obj)

    if cursor == 0 and len(items) > limit:
        items = items[-limit:]
    elif cursor > 0 and len(items) > limit:
        items = items[:limit]
        max_seq = int(items[-1]["seq"])
    return items, max_seq


# ==============================================================================
# 工作区全局批次枚举助手
# ==============================================================================

def list_all_batches() -> list[dict[str, Any]]:
    ws_dir = get_paths()["workspaces"]
    if not ws_dir.exists():
        return []
    out: list[dict[str, Any]] = []
    for sub in sorted(p for p in ws_dir.iterdir() if p.is_dir()):
        db_file = sub / "state.db"
        if not db_file.is_file():
            continue
        try:
            with BatchStore(sub.name, workspace_root=sub) as st:
                b = st.get_batch()
                if b:
                    b["stats"] = st.get_batch_summary_stats()
                    out.append(b)
        except Exception:
            continue
    out.sort(key=lambda x: float(x.get("updated_at") or 0.0), reverse=True)
    return out


def _normalize_input_root(path_str: str) -> str:
    try:
        return os.path.normcase(str(Path(path_str).resolve()))
    except Exception:
        return os.path.normcase(str(path_str or "").strip().rstrip("\\/"))


def find_existing_batch(name: str, input_root: str) -> Optional[dict[str, Any]]:
    """查找同名称且同归一化 input_root 的已有批次（命中则返回最近更新的一条）。"""
    target_name = str(name or "").strip()
    target_root = _normalize_input_root(input_root)
    if not target_name or not target_root:
        return None
    for b in list_all_batches():
        if str(b.get("name") or "").strip() == target_name and _normalize_input_root(str(b.get("input_root") or "")) == target_root:
            return b
    return None


def _next_available_batch_id(base_name: str) -> str:
    ws_dir = get_paths()["workspaces"]
    ws_dir.mkdir(parents=True, exist_ok=True)
    safe = sanitize_batch_dir_name(base_name, max_len=48)
    cand = safe
    if not (ws_dir / cand).exists():
        return cand
    idx = 2
    while (ws_dir / f"{safe}_{idx}").exists():
        idx += 1
    return f"{safe}_{idx}"


def create_batch(name: str, input_root: str, mode: str = "bulk", batch_id: Optional[str] = None) -> dict[str, Any]:
    if batch_id:
        if "/" in batch_id or "\\" in batch_id or ".." in batch_id:
            raise ValueError(f"非法批次 ID：{batch_id}")
        bid = batch_id
    else:
        bid = _next_available_batch_id(name)
    with BatchStore(bid) as st:
        b = st.create_or_update_batch(name=name, input_root=input_root, mode=mode, status="pending")
        b["stats"] = st.get_batch_summary_stats()
        return b


def delete_batch_workspace(batch_id: str) -> bool:
    """安全删除 workspaces/<batch_id> 工作区目录（严格防路径穿越，绝不碰 input_root）。"""
    bid = str(batch_id or "").strip()
    if not bid or bid in (".", "..") or "/" in bid or "\\" in bid or ".." in bid:
        raise ValueError(f"非法批次 ID，拒绝删除：{batch_id}")
    ws_root = get_paths()["workspaces"].resolve()
    target = (ws_root / bid).resolve()
    if target == ws_root or ws_root not in target.parents:
        raise ValueError(f"路径安全校验失败，拒绝删除工作区外路径：{target}")
    if not target.exists():
        return False
    if not target.is_dir():
        raise ValueError(f"目标并非目录：{target}")
    last_err: Optional[Exception] = None
    for attempt in range(5):
        try:
            shutil.rmtree(target)
            return True
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.15 * (attempt + 1))
    raise RuntimeError(f"删除批次工作区失败（可能被占用）：{last_err}")
