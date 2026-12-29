from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class VaultDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                PRAGMA temp_store=MEMORY;

                CREATE TABLE IF NOT EXISTS vault_items (
                    id TEXT PRIMARY KEY,
                    rel_path TEXT UNIQUE NOT NULL,
                    item_type TEXT NOT NULL,           -- 'pkg' | 'folder' | 'image'
                    platform TEXT NOT NULL,            -- 'PS5' | 'PS4' | 'UNKNOWN'
                    title_id TEXT NOT NULL DEFAULT '',
                    content_id TEXT NOT NULL DEFAULT '',
                    title_name TEXT NOT NULL,
                    version TEXT NOT NULL DEFAULT '',
                    required_fw TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    icon_file TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ready',
                    mtime REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS inbox_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_name TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    status TEXT NOT NULL,              -- 'queued' | 'extracting' | 'completed' | 'failed'
                    message TEXT NOT NULL DEFAULT '',
                    output_rel_path TEXT NOT NULL DEFAULT '',
                    archive_deleted INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    finished_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS pending_installs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vault_item_id TEXT UNIQUE NOT NULL,
                    destination_dir TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',  -- 'queued' | 'submitted' | 'failed'
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_cache (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS wishlist (
                    slug TEXT PRIMARY KEY,
                    note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS catalog_games (
                    slug TEXT PRIMARY KEY,
                    rawg_id INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL,
                    subtitle TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT 'PS5',
                    genres_json TEXT NOT NULL DEFAULT '[]',
                    year INTEGER NOT NULL DEFAULT 0,
                    released TEXT NOT NULL DEFAULT '',
                    added_count INTEGER NOT NULL DEFAULT 0,
                    heat_rank INTEGER NOT NULL DEFAULT 9999,
                    heat_score INTEGER NOT NULL DEFAULT 85,
                    size_hint TEXT NOT NULL DEFAULT '--',
                    title_ids_json TEXT NOT NULL DEFAULT '[]',
                    cover_url TEXT NOT NULL DEFAULT '',
                    highlights_json TEXT NOT NULL DEFAULT '[]',
                    summary TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'rawg',
                    translated INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS baidu_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_type TEXT NOT NULL,           -- 'download' | 'transfer'
                    source_label TEXT NOT NULL,
                    remote_path TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,             -- 'queued' | 'running' | 'moving' | 'completed' | 'failed'
                    progress_percent REAL NOT NULL DEFAULT 0,
                    speed_text TEXT NOT NULL DEFAULT '',
                    size_text TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    finished_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS baidu_seen (
                    remote_key TEXT PRIMARY KEY,
                    downloaded_at REAL NOT NULL
                );
                """
            )
            # 无损迁移旧表缺少的新列与索引
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(catalog_games)").fetchall()}
            if "released" not in cols:
                conn.execute("ALTER TABLE catalog_games ADD COLUMN released TEXT NOT NULL DEFAULT ''")
            if "added_count" not in cols:
                conn.execute("ALTER TABLE catalog_games ADD COLUMN added_count INTEGER NOT NULL DEFAULT 0")
            if "aliases_json" not in cols:
                conn.execute("ALTER TABLE catalog_games ADD COLUMN aliases_json TEXT NOT NULL DEFAULT '[]'")
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_cat_released ON catalog_games(released DESC);
                CREATE INDEX IF NOT EXISTS idx_cat_added ON catalog_games(added_count DESC);
                CREATE INDEX IF NOT EXISTS idx_cat_platform ON catalog_games(platform);
                CREATE INDEX IF NOT EXISTS idx_cat_translated ON catalog_games(translated);
                """
            )

    def replace_vault_items(self, items: list[dict[str, Any]]) -> None:
        now = time.time()
        with self._conn() as conn:
            existing_ids = {r["id"] for r in conn.execute("SELECT id FROM vault_items").fetchall()}
            new_ids = {it["id"] for it in items}
            for dead_id in existing_ids - new_ids:
                conn.execute("DELETE FROM vault_items WHERE id = ?", (dead_id,))
                conn.execute("DELETE FROM pending_installs WHERE vault_item_id = ?", (dead_id,))

            for it in items:
                conn.execute(
                    """
                    INSERT INTO vault_items (
                        id, rel_path, item_type, platform, title_id, content_id,
                        title_name, version, required_fw, size_bytes, icon_file,
                        status, mtime, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        rel_path=excluded.rel_path,
                        item_type=excluded.item_type,
                        platform=excluded.platform,
                        title_id=excluded.title_id,
                        content_id=excluded.content_id,
                        title_name=excluded.title_name,
                        version=excluded.version,
                        required_fw=excluded.required_fw,
                        size_bytes=excluded.size_bytes,
                        icon_file=excluded.icon_file,
                        status=excluded.status,
                        mtime=excluded.mtime,
                        updated_at=excluded.updated_at
                    """,
                    (
                        it["id"],
                        it["rel_path"],
                        it["item_type"],
                        it["platform"],
                        it.get("title_id", ""),
                        it.get("content_id", ""),
                        it["title_name"],
                        it.get("version", ""),
                        it.get("required_fw", ""),
                        int(it.get("size_bytes", 0)),
                        it.get("icon_file", ""),
                        it.get("status", "ready"),
                        float(it.get("mtime", now)),
                        now,
                    ),
                )

    def list_vault_items(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM vault_items ORDER BY updated_at DESC, title_name ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_vault_item(self, item_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM vault_items WHERE id = ?", (item_id,)).fetchone()
            return dict(row) if row else None

    def delete_vault_item(self, item_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM vault_items WHERE id = ?", (item_id,))
            conn.execute("DELETE FROM pending_installs WHERE vault_item_id = ?", (item_id,))

    def create_inbox_job(self, source_name: str, source_path: str) -> int:
        now = time.time()
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO inbox_jobs (source_name, source_path, status, message, created_at)
                VALUES (?, ?, 'extracting', '正在解压与校验...', ?)
                """,
                (source_name, source_path, now),
            )
            return int(cur.lastrowid)

    def finish_inbox_job(
        self,
        job_id: int,
        status: str,
        message: str,
        output_rel_path: str = "",
        archive_deleted: bool = False,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE inbox_jobs
                SET status = ?, message = ?, output_rel_path = ?,
                    archive_deleted = ?, finished_at = ?
                WHERE id = ?
                """,
                (status, message, output_rel_path, 1 if archive_deleted else 0, time.time(), job_id),
            )

    def list_inbox_jobs(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM inbox_jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def add_pending_install(self, vault_item_id: str, destination_dir: str = "") -> dict[str, Any]:
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO pending_installs (vault_item_id, destination_dir, status, last_error, created_at)
                VALUES (?, ?, 'queued', '', ?)
                ON CONFLICT(vault_item_id) DO UPDATE SET
                    destination_dir=excluded.destination_dir,
                    status='queued',
                    last_error=''
                """,
                (vault_item_id, destination_dir, now),
            )
            row = conn.execute(
                "SELECT * FROM pending_installs WHERE vault_item_id = ?", (vault_item_id,)
            ).fetchone()
            return dict(row)

    def remove_pending_install(self, vault_item_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM pending_installs WHERE vault_item_id = ?", (vault_item_id,))

    def update_pending_status(self, vault_item_id: str, status: str, last_error: str = "") -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE pending_installs SET status = ?, last_error = ? WHERE vault_item_id = ?",
                (status, last_error, vault_item_id),
            )

    def list_pending_installs(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT p.*, v.title_name, v.title_id, v.item_type, v.rel_path, v.size_bytes, v.platform
                FROM pending_installs p
                JOIN vault_items v ON p.vault_item_id = v.id
                ORDER BY p.created_at ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def set_cache(self, key: str, value: Any) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO kv_cache (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), time.time()),
            )

    def get_cache(self, key: str) -> tuple[Any, float] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value_json, updated_at FROM kv_cache WHERE key = ?", (key,)
            ).fetchone()
            if not row:
                return None
            return json.loads(row["value_json"]), float(row["updated_at"])

    def list_wishlist(self) -> set[str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT slug FROM wishlist").fetchall()
            return {r["slug"] for r in rows}

    def toggle_wishlist(self, slug: str) -> bool:
        with self._conn() as conn:
            row = conn.execute("SELECT slug FROM wishlist WHERE slug = ?", (slug,)).fetchone()
            if row:
                conn.execute("DELETE FROM wishlist WHERE slug = ?", (slug,))
                return False
            conn.execute(
                "INSERT INTO wishlist (slug, note, created_at) VALUES (?, '', ?)",
                (slug, time.time()),
            )
            return True

    def upsert_catalog_batch(self, items: list[dict[str, Any]], overwrite_curated: bool = False) -> None:
        if not items:
            return
        now = time.time()
        with self._conn() as conn:
            for g in items:
                existing = conn.execute(
                    "SELECT source, translated, title, summary, highlights_json FROM catalog_games WHERE slug = ?",
                    (g["slug"],),
                ).fetchone()
                if existing and existing["source"] == "curated" and not overwrite_curated:
                    if g.get("rawg_id"):
                        conn.execute(
                            "UPDATE catalog_games SET rawg_id = ?, updated_at = ? WHERE slug = ?",
                            (int(g["rawg_id"]), now, g["slug"]),
                        )
                    continue

                title = g["title"]
                summary = g.get("summary", "")
                highlights_json = json.dumps(g.get("highlights", []), ensure_ascii=False)
                translated = int(g.get("translated", 0))
                if existing and existing["translated"] == 1 and not translated:
                    title = existing["title"]
                    summary = existing["summary"]
                    highlights_json = existing["highlights_json"]
                    translated = 1

                released = str(g.get("released") or "").strip()
                year = int(g.get("year") or 0)
                if not released and year > 0:
                    released = f"{year}-06-15"
                if not year and len(released) >= 4 and released[:4].isdigit():
                    year = int(released[:4])
                added_count = int(g.get("added_count") or 0)

                conn.execute(
                    """
                    INSERT INTO catalog_games (
                        slug, rawg_id, title, subtitle, platform, genres_json,
                        year, released, added_count, heat_rank, heat_score, size_hint, title_ids_json,
                        cover_url, highlights_json, summary, source, translated, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slug) DO UPDATE SET
                        rawg_id=CASE WHEN excluded.rawg_id > 0 THEN excluded.rawg_id ELSE catalog_games.rawg_id END,
                        title=excluded.title,
                        subtitle=excluded.subtitle,
                        platform=excluded.platform,
                        genres_json=excluded.genres_json,
                        year=CASE WHEN excluded.year > 0 THEN excluded.year ELSE catalog_games.year END,
                        released=CASE WHEN excluded.released != '' THEN excluded.released ELSE catalog_games.released END,
                        added_count=CASE WHEN excluded.added_count > 0 THEN excluded.added_count ELSE catalog_games.added_count END,
                        heat_rank=MIN(catalog_games.heat_rank, excluded.heat_rank),
                        heat_score=CASE WHEN excluded.heat_score > 0 THEN excluded.heat_score ELSE catalog_games.heat_score END,
                        size_hint=excluded.size_hint,
                        title_ids_json=excluded.title_ids_json,
                        cover_url=CASE WHEN excluded.cover_url != '' THEN excluded.cover_url ELSE catalog_games.cover_url END,
                        highlights_json=excluded.highlights_json,
                        summary=excluded.summary,
                        source=excluded.source,
                        translated=excluded.translated,
                        updated_at=excluded.updated_at
                    """,
                    (
                        g["slug"],
                        int(g.get("rawg_id", 0)),
                        title,
                        g.get("subtitle", ""),
                        g.get("platform", "PS5"),
                        json.dumps(g.get("genres", []), ensure_ascii=False),
                        year,
                        released,
                        added_count,
                        int(g.get("heat_rank", 9999)),
                        int(g.get("heat_score", 85)),
                        g.get("size_hint", "--"),
                        json.dumps(g.get("title_ids", []), ensure_ascii=False),
                        g.get("cover_url", ""),
                        highlights_json,
                        summary,
                        g.get("source", "rawg"),
                        translated,
                        now,
                    ),
                )

    def update_catalog_translations_batch(self, rows: list[tuple[str, str, str, list[str], str, list[str]]]) -> int:
        if not rows:
            return 0
        now = time.time()
        with self._conn() as conn:
            cnt = 0
            for slug, title, summary, highlights, size_hint, aliases in rows:
                hl_json = json.dumps(highlights, ensure_ascii=False)
                al_json = json.dumps(aliases[:10], ensure_ascii=False) if aliases else None
                if size_hint and al_json is not None:
                    cur = conn.execute(
                        """
                        UPDATE catalog_games
                        SET title = ?, summary = ?, highlights_json = ?, size_hint = ?, aliases_json = ?, translated = 1, updated_at = ?
                        WHERE slug = ? AND source != 'curated'
                        """,
                        (title, summary, hl_json, size_hint, al_json, now, slug),
                    )
                elif size_hint:
                    cur = conn.execute(
                        """
                        UPDATE catalog_games
                        SET title = ?, summary = ?, highlights_json = ?, size_hint = ?, translated = 1, updated_at = ?
                        WHERE slug = ? AND source != 'curated'
                        """,
                        (title, summary, hl_json, size_hint, now, slug),
                    )
                else:
                    cur = conn.execute(
                        """
                        UPDATE catalog_games
                        SET title = ?, summary = ?, highlights_json = ?, translated = 1, updated_at = ?
                        WHERE slug = ? AND source != 'curated'
                        """,
                        (title, summary, hl_json, now, slug),
                    )
                cnt += cur.rowcount
            return cnt

    # ---- Catalog (curated + RAWG auto-expanded) ----
    def upsert_catalog_game(self, g: dict[str, Any], overwrite_curated: bool = False) -> None:
        now = time.time()
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT source, translated, title, summary, highlights_json FROM catalog_games WHERE slug = ?",
                (g["slug"],),
            ).fetchone()
            if existing and existing["source"] == "curated" and not overwrite_curated:
                # 保留手工精修中文条目，只补 rawg_id
                if g.get("rawg_id"):
                    conn.execute(
                        "UPDATE catalog_games SET rawg_id = ?, updated_at = ? WHERE slug = ?",
                        (int(g["rawg_id"]), now, g["slug"]),
                    )
                return

            # 已翻译过的 RAWG 条目保留已有中文翻译
            title = g["title"]
            summary = g.get("summary", "")
            highlights_json = json.dumps(g.get("highlights", []), ensure_ascii=False)
            translated = int(g.get("translated", 0))
            if existing and existing["translated"] == 1 and not translated:
                title = existing["title"]
                summary = existing["summary"]
                highlights_json = existing["highlights_json"]
                translated = 1

            released = str(g.get("released") or "").strip()
            year = int(g.get("year") or 0)
            if not released and year > 0:
                released = f"{year}-06-15"
            if not year and len(released) >= 4 and released[:4].isdigit():
                year = int(released[:4])
            added_count = int(g.get("added_count") or 0)

            conn.execute(
                """
                INSERT INTO catalog_games (
                    slug, rawg_id, title, subtitle, platform, genres_json,
                    year, released, added_count, heat_rank, heat_score, size_hint, title_ids_json,
                    cover_url, highlights_json, summary, source, translated, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    rawg_id=CASE WHEN excluded.rawg_id > 0 THEN excluded.rawg_id ELSE catalog_games.rawg_id END,
                    title=excluded.title,
                    subtitle=excluded.subtitle,
                    platform=excluded.platform,
                    genres_json=excluded.genres_json,
                    year=CASE WHEN excluded.year > 0 THEN excluded.year ELSE catalog_games.year END,
                    released=CASE WHEN excluded.released != '' THEN excluded.released ELSE catalog_games.released END,
                    added_count=CASE WHEN excluded.added_count > 0 THEN excluded.added_count ELSE catalog_games.added_count END,
                    heat_rank=MIN(catalog_games.heat_rank, excluded.heat_rank),
                    heat_score=CASE WHEN excluded.heat_score > 0 THEN excluded.heat_score ELSE catalog_games.heat_score END,
                    size_hint=excluded.size_hint,
                    title_ids_json=excluded.title_ids_json,
                    cover_url=CASE WHEN excluded.cover_url != '' THEN excluded.cover_url ELSE catalog_games.cover_url END,
                    highlights_json=excluded.highlights_json,
                    summary=excluded.summary,
                    source=excluded.source,
                    translated=excluded.translated,
                    updated_at=excluded.updated_at
                """,
                (
                    g["slug"],
                    int(g.get("rawg_id", 0)),
                    title,
                    g.get("subtitle", ""),
                    g.get("platform", "PS5"),
                    json.dumps(g.get("genres", []), ensure_ascii=False),
                    year,
                    released,
                    added_count,
                    int(g.get("heat_rank", 9999)),
                    int(g.get("heat_score", 85)),
                    g.get("size_hint", "--"),
                    json.dumps(g.get("title_ids", []), ensure_ascii=False),
                    g.get("cover_url", ""),
                    highlights_json,
                    summary,
                    g.get("source", "rawg"),
                    translated,
                    now,
                ),
            )

    def _row_to_catalog(self, r: sqlite3.Row) -> dict[str, Any]:
        keys = set(r.keys())
        return {
            "slug": r["slug"],
            "rawg_id": r["rawg_id"],
            "title": r["title"],
            "subtitle": r["subtitle"],
            "platform": r["platform"],
            "genres": json.loads(r["genres_json"] or "[]"),
            "year": r["year"],
            "released": r["released"],
            "added_count": r["added_count"],
            "heat_rank": r["heat_rank"],
            "heat_score": r["heat_score"],
            "size_hint": r["size_hint"],
            "title_ids": json.loads(r["title_ids_json"] or "[]"),
            "cover_url": r["cover_url"],
            "highlights": json.loads(r["highlights_json"] or "[]"),
            "aliases": json.loads(r["aliases_json"] or "[]") if "aliases_json" in keys else [],
            "summary": r["summary"],
            "source": r["source"],
            "translated": bool(r["translated"]),
            "updated_at": r["updated_at"],
        }

    def update_catalog_aliases_batch(self, rows: list[tuple[str, list[str]]]) -> int:
        if not rows:
            return 0
        now = time.time()
        with self._conn() as conn:
            cnt = 0
            for slug, new_aliases in rows:
                ex = conn.execute("SELECT aliases_json FROM catalog_games WHERE slug = ?", (slug,)).fetchone()
                if not ex:
                    continue
                merged: list[str] = []
                for a in json.loads(ex["aliases_json"] or "[]") + list(new_aliases):
                    s = str(a).strip()
                    if s and s.lower() not in {x.lower() for x in merged}:
                        merged.append(s)
                conn.execute(
                    "UPDATE catalog_games SET aliases_json = ?, updated_at = ? WHERE slug = ?",
                    (json.dumps(merged[:12], ensure_ascii=False), now, slug),
                )
                cnt += 1
            return cnt

    def list_games_missing_aliases(self, limit: int = 240) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM catalog_games
                WHERE (aliases_json = '[]' OR aliases_json = '') AND translated = 1
                ORDER BY CASE WHEN source = 'curated' THEN 0 WHEN year >= 2025 THEN 1 ELSE 2 END ASC,
                         added_count DESC, heat_score DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_catalog(r) for r in rows]

    def catalog_stats(self) -> dict[str, int]:
        with self._conn() as conn:
            total = conn.execute("SELECT COUNT(*) FROM catalog_games").fetchone()[0]
            translated = conn.execute("SELECT COUNT(*) FROM catalog_games WHERE translated = 1").fetchone()[0]
            ps5_cnt = conn.execute("SELECT COUNT(*) FROM catalog_games WHERE platform = 'PS5'").fetchone()[0]
            return {"total": total, "translated": translated, "ps5": ps5_cnt, "ps4": total - ps5_cnt}

    def list_catalog_genres(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT genres_json FROM catalog_games").fetchall()
            gs: set[str] = set()
            for r in rows:
                for g in json.loads(r[0] or "[]"):
                    if g:
                        gs.add(g)
            return sorted(gs)

    def query_catalog_page(
        self,
        *,
        q: str = "",
        platform: str = "ALL",
        genre: str = "ALL",
        sort: str = "heat",
        page: int = 1,
        page_size: int = 36,
        slug_whitelist: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []

        if platform in ("PS5", "PS4"):
            where.append("platform = ?")
            params.append(platform)
        if genre and genre != "ALL":
            where.append("genres_json LIKE ?")
            params.append(f'%"{genre}"%')
        if q.strip():
            like = f"%{q.strip()}%"
            where.append("(title LIKE ? OR subtitle LIKE ? OR slug LIKE ? OR summary LIKE ? OR title_ids_json LIKE ? OR genres_json LIKE ?)")
            params.extend([like, like, like, like, like, like])
        if slug_whitelist is not None:
            if not slug_whitelist:
                return [], 0
            placeholders = ",".join("?" for _ in slug_whitelist)
            where.append(f"slug IN ({placeholders})")
            params.extend(sorted(slug_whitelist))

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        if sort in ("released", "year"):
            order_sql = (
                "ORDER BY "
                "CASE WHEN released = '' THEN 2 WHEN released > date('now') THEN 1 ELSE 0 END ASC, "
                "released DESC, added_count DESC, heat_score DESC"
            )
        elif sort == "score":
            order_sql = "ORDER BY heat_score DESC, added_count DESC, released DESC"
        else:
            order_sql = "ORDER BY CASE WHEN source = 'curated' THEN 0 ELSE 1 END ASC, heat_rank ASC, added_count DESC, heat_score DESC"

        offset = max(0, (page - 1) * page_size)
        with self._conn() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM catalog_games {where_sql}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM catalog_games {where_sql} {order_sql} LIMIT ? OFFSET ?",
                [*params, page_size, offset],
            ).fetchall()
            return [self._row_to_catalog(r) for r in rows], int(total)

    def list_catalog_games(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM catalog_games ORDER BY heat_rank ASC, added_count DESC, heat_score DESC"
            ).fetchall()
            return [self._row_to_catalog(r) for r in rows]

    def get_catalog_game(self, slug: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM catalog_games WHERE slug = ?", (slug,)).fetchone()
            return self._row_to_catalog(row) if row else None

    def list_untranslated_catalog(self, limit: int = 36) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM catalog_games
                WHERE translated = 0
                ORDER BY CASE WHEN year >= 2025 THEN 0 ELSE 1 END ASC,
                         added_count DESC, heat_rank ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_catalog(r) for r in rows]

    def update_catalog_translation(
        self, slug: str, title: str, summary: str, highlights: list[str], size_hint: str = ""
    ) -> None:
        with self._conn() as conn:
            if size_hint:
                conn.execute(
                    """
                    UPDATE catalog_games
                    SET title = ?, summary = ?, highlights_json = ?, size_hint = ?, translated = 1, updated_at = ?
                    WHERE slug = ? AND source != 'curated'
                    """,
                    (title, summary, json.dumps(highlights, ensure_ascii=False), size_hint, time.time(), slug),
                )
            else:
                conn.execute(
                    """
                    UPDATE catalog_games
                    SET title = ?, summary = ?, highlights_json = ?, translated = 1, updated_at = ?
                    WHERE slug = ? AND source != 'curated'
                    """,
                    (title, summary, json.dumps(highlights, ensure_ascii=False), time.time(), slug),
                )

    # ---- Baidu Pan jobs ----
    def create_baidu_job(self, job_type: str, source_label: str, remote_path: str = "", status: str = "queued") -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO baidu_jobs (job_type, source_label, remote_path, status, message, created_at)
                VALUES (?, ?, ?, ?, '排队等待中...', ?)
                """,
                (job_type, source_label, remote_path, status, time.time()),
            )
            return int(cur.lastrowid)

    def update_baidu_job(
        self,
        job_id: int,
        *,
        status: str | None = None,
        progress_percent: float | None = None,
        speed_text: str | None = None,
        size_text: str | None = None,
        message: str | None = None,
        finished: bool = False,
    ) -> None:
        fields: list[str] = []
        vals: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
        if progress_percent is not None:
            fields.append("progress_percent = ?")
            vals.append(float(progress_percent))
        if speed_text is not None:
            fields.append("speed_text = ?")
            vals.append(speed_text)
        if size_text is not None:
            fields.append("size_text = ?")
            vals.append(size_text)
        if message is not None:
            fields.append("message = ?")
            vals.append(message)
        if finished:
            fields.append("finished_at = ?")
            vals.append(time.time())
        if not fields:
            return
        vals.append(job_id)
        with self._conn() as conn:
            conn.execute(f"UPDATE baidu_jobs SET {', '.join(fields)} WHERE id = ?", vals)

    def get_baidu_job(self, job_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM baidu_jobs WHERE id = ?", (int(job_id),)).fetchone()
            return dict(row) if row else None

    def cancel_active_baidu_jobs(self, reason: str = "已手动停止") -> list[int]:
        now = time.time()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id FROM baidu_jobs WHERE status IN ('running', 'queued', 'moving')"
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            if ids:
                conn.execute(
                    """
                    UPDATE baidu_jobs
                    SET status = 'cancelled', speed_text = '', message = ?, finished_at = ?
                    WHERE status IN ('running', 'queued', 'moving')
                    """,
                    (reason, now),
                )
            return ids

    def list_baidu_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM baidu_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def mark_baidu_seen(self, remote_key: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO baidu_seen (remote_key, downloaded_at) VALUES (?, ?)",
                (remote_key, time.time()),
            )

    def is_baidu_seen(self, remote_key: str) -> bool:
        with self._conn() as conn:
            row = conn.execute("SELECT 1 FROM baidu_seen WHERE remote_key = ?", (remote_key,)).fetchone()
            return row is not None

    def clear_finished_history(self) -> dict[str, int]:
        with self._conn() as conn:
            c1 = conn.execute(
                "DELETE FROM baidu_jobs WHERE status IN ('completed', 'failed', 'cancelled')"
            ).rowcount
            c2 = conn.execute(
                "DELETE FROM inbox_jobs WHERE status IN ('completed', 'failed')"
            ).rowcount
            return {"baidu_cleared": int(c1 or 0), "inbox_cleared": int(c2 or 0)}
