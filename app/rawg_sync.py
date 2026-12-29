from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import httpx

from .catalog import CATALOG_GAMES
from .config import Settings
from .db import VaultDB
from .search_engine import BUILTIN_ALIASES

logger = logging.getLogger("ps5_vault.rawg")

GENRE_ZH = {
    "action": "动作",
    "rpg": "角色扮演",
    "role-playing-games-rpg": "角色扮演",
    "adventure": "剧情冒险",
    "shooter": "射击",
    "strategy": "策略",
    "puzzle": "平台解谜",
    "platformer": "平台解谜",
    "racing": "竞速",
    "sports": "体育",
    "fighting": "格斗",
    "simulation": "模拟经营",
    "indie": "独立精品",
    "arcade": "街机",
    "family": "合家欢",
    "casual": "休闲",
    "massively-multiplayer": "多人联机",
}

CURATED_RELEASE_DATES = {
    "black-myth-wukong": "2024-08-20",
    "elden-ring": "2022-02-25",
    "god-of-war-ragnarok": "2022-11-09",
    "cyberpunk-2077": "2022-02-15",
    "monster-hunter-wilds": "2025-02-28",
    "marvels-spider-man-2": "2023-10-20",
    "ghost-of-tsushima": "2021-08-20",
    "stellar-blade": "2024-04-26",
    "red-dead-redemption-2": "2018-10-26",
    "split-fiction": "2025-03-06",
    "it-takes-two": "2021-03-26",
    "baldurs-gate-3": "2023-09-06",
    "resident-evil-4-remake": "2023-03-24",
    "final-fantasy-vii-rebirth": "2024-02-29",
    "the-last-of-us-part-1": "2022-09-02",
    "the-last-of-us-part-2-remastered": "2024-01-19",
    "sekiro": "2019-03-22",
    "horizon-forbidden-west": "2022-02-18",
    "death-stranding-dc": "2021-09-24",
    "silent-hill-2-remake": "2024-10-08",
    "final-fantasy-xvi": "2023-06-22",
    "ratchet-and-clank-rift-apart": "2021-06-11",
    "marvels-spider-man-remastered": "2020-11-12",
    "god-of-war-2018": "2018-04-20",
    "uncharted-legacy-of-thieves": "2022-01-28",
    "persona-5-royal": "2022-10-21",
    "witcher-3-next-gen": "2022-12-14",
    "devil-may-cry-5-se": "2020-11-12",
    "metaphor-refantazio": "2024-10-11",
    "rise-of-the-ronin": "2024-03-22",
}


def extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    return json.loads(text)


class RawgSyncService:
    def __init__(self, settings: Settings, db: VaultDB) -> None:
        self.settings = settings
        self.db = db
        self._sync_lock = asyncio.Lock()
        self._translate_wake = asyncio.Event()
        self.syncing = False
        self.translating = False
        self.last_status: dict[str, Any] = {
            "syncing": False,
            "translating": False,
            "last_sync_at": 0,
            "last_added": 0,
            "last_error": "",
            "phase": "",
        }
        self._bg_sched_task: asyncio.Task[None] | None = None
        self._bg_trans_task: asyncio.Task[None] | None = None

    def seed_curated(self) -> None:
        for idx, g in enumerate(CATALOG_GAMES):
            self.db.upsert_catalog_game(
                {
                    **g,
                    "released": CURATED_RELEASE_DATES.get(g["slug"], f"{g['year']}-06-15"),
                    "added_count": 20000 - idx * 250,
                    "source": "curated",
                    "translated": 1,
                },
                overwrite_curated=True,
            )
        # 写入内置高频中文昵称种子
        self.db.update_catalog_aliases_batch(list(BUILTIN_ALIASES.items()))
        cached = self.db.get_cache("rawg_sync_status")
        if cached:
            self.last_status.update(cached[0])
            self.last_status["syncing"] = False
            self.last_status["translating"] = False

    def start_background_loop(self) -> None:
        if not self._bg_sched_task or self._bg_sched_task.done():
            self._bg_sched_task = asyncio.create_task(self._scheduler())
        if not self._bg_trans_task or self._bg_trans_task.done():
            self._bg_trans_task = asyncio.create_task(self._translation_loop())

    async def stop(self) -> None:
        for t in (self._bg_sched_task, self._bg_trans_task):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    def get_status(self) -> dict[str, Any]:
        stats = self.db.catalog_stats()
        return {
            **self.last_status,
            "syncing": self.syncing,
            "translating": self.translating,
            "model": self.settings.translate_model,
            **stats,
        }

    def _rawg_client(self, timeout: float = 22.0) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
        if self.settings.rawg_proxy:
            kwargs["proxy"] = self.settings.rawg_proxy
        return httpx.AsyncClient(**kwargs)

    async def _scheduler(self) -> None:
        await asyncio.sleep(6)
        while True:
            try:
                if self.settings.rawg_api_key:
                    stats = self.db.catalog_stats()
                    last_ts = float(self.last_status.get("last_sync_at") or 0)
                    interval_sec = self.settings.rawg_sync_interval_hours * 3600
                    # 首次库量不足 500 或超过定时周期时自动同步
                    if stats["total"] < 500 or (time.time() - last_ts >= interval_sec):
                        await self.sync_now()
                    elif stats["translated"] < stats["total"]:
                        self._translate_wake.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Scheduled RAWG sync error: %s", exc)
            await asyncio.sleep(3600)

    def _convert_rawg_item(
        self,
        item: dict[str, Any],
        rank_hint: int,
        force_platform: str | None = None,
    ) -> dict[str, Any] | None:
        slug = str(item.get("slug") or "").strip()
        name = str(item.get("name") or "").strip()
        cover = str(item.get("background_image") or "").strip()
        if not slug or not name or not cover:
            return None

        plats = [p.get("platform", {}).get("id") for p in item.get("platforms") or []]
        if force_platform:
            platform = force_platform
        else:
            platform = "PS5" if 187 in plats else ("PS4" if 18 in plats else "PS5")

        genres: list[str] = []
        for gn in item.get("genres") or []:
            g_slug = str(gn.get("slug") or "").lower()
            zh = GENRE_ZH.get(g_slug, gn.get("name") or "")
            if zh and zh not in genres:
                genres.append(zh)
        if not genres:
            genres = ["动作"]

        released = str(item.get("released") or "").strip()
        if len(released) > 10:
            released = released[:10]
        year = int(released[:4]) if len(released) >= 4 and released[:4].isdigit() else 0
        added = int(item.get("added") or 0)
        meta = item.get("metacritic")
        rating = float(item.get("rating") or 0.0)
        if isinstance(meta, int) and meta > 0:
            heat_score = meta
        elif rating > 0:
            heat_score = min(96, max(72, int(round(rating * 20))))
        else:
            # 尚未发售/尚无评分的新游按关注度估一个合理热度分
            heat_score = 92 if added >= 500 else (88 if added >= 150 else 84)

        tags = [t.get("name") for t in (item.get("tags") or [])[:4] if t.get("name")]
        fallback_sum = f"{name}（{released or '待定'}），PlayStation {platform} {'/'.join(genres[:2])}作品。"

        return {
            "slug": slug,
            "rawg_id": int(item.get("id") or 0),
            "title": name,
            "subtitle": name,
            "platform": platform,
            "genres": genres[:3],
            "year": year,
            "released": released,
            "added_count": added,
            "heat_rank": rank_hint,
            "heat_score": heat_score,
            "size_hint": "待评估",
            "title_ids": [],
            "cover_url": cover,
            "highlights": tags[:3] or genres[:2],
            "summary": fallback_sum,
            "source": "rawg",
            "translated": 0,
        }

    async def sync_now(self) -> dict[str, Any]:
        """多桶均衡拉取：约 1,450 款（~78% PS5 含全部 2025/2026 新游 + ~22% PS4 经典热门）。"""
        if not self.settings.rawg_api_key:
            raise ValueError("未配置 RAWG_API_KEY")
        if self._sync_lock.locked():
            return self.get_status()

        async with self._sync_lock:
            self.syncing = True
            self.last_status["syncing"] = True
            self.last_status["last_error"] = ""
            self.last_status["phase"] = "正在从 RAWG 多桶拉取 PS5 新游与热门大作..."

            curated_slugs = {g["slug"] for g in CATALOG_GAMES}
            curated_norm = {
                re.sub(r"[^a-z0-9]+", "", g["subtitle"].lower())
                for g in CATALOG_GAMES
                if g.get("subtitle")
            }

            # 精确多桶策略：全部 2025-2027 PS5 新游 + 2020-2024 PS5 主力 + PS4 经典热门
            buckets: list[tuple[str, dict[str, Any], int, str | None]] = [
                (
                    "PS5 2025-2027 新游",
                    {"platforms": "187", "dates": "2025-01-01,2027-12-31", "ordering": "-added", "page_size": 40},
                    7,
                    "PS5",
                ),
                (
                    "PS5 2020-2024 热门",
                    {"platforms": "187", "dates": "2020-01-01,2024-12-31", "ordering": "-added", "page_size": 40},
                    22,
                    "PS5",
                ),
                (
                    "PS4 经典必玩",
                    {"platforms": "18", "ordering": "-added", "page_size": 40},
                    10,
                    None,
                ),
            ]

            seen_slugs: set[str] = set()
            upserted = 0
            rank_cursor = len(CATALOG_GAMES) + 1

            try:
                async with self._rawg_client(timeout=25.0) as client:
                    # 顺手定向补录极高关注的 2025/2026 重点关注大作（防止 RAWG 漏打 PS5 平台标签）
                    spotlight_queries = ["Phantom Blade Zero", "Marvel's Wolverine", "Ghost of Yotei", "Grand Theft Auto VI", "Death Stranding 2"]
                    for sq in spotlight_queries:
                        try:
                            r = await client.get(
                                "https://api.rawg.io/api/games",
                                params={"key": self.settings.rawg_api_key, "search": sq, "page_size": 2},
                            )
                            if r.status_code == 200:
                                results = r.json().get("results") or []
                                if results:
                                    rec = self._convert_rawg_item(results[0], rank_cursor, force_platform="PS5")
                                    if rec and rec["slug"] not in seen_slugs and rec["slug"] not in curated_slugs:
                                        seen_slugs.add(rec["slug"])
                                        self.db.upsert_catalog_game(rec)
                                        rank_cursor += 1
                                        upserted += 1
                        except Exception:
                            pass

                    for label, base_params, max_pages, force_pf in buckets:
                        self.last_status["phase"] = f"正在拉取 {label}..."
                        for page in range(1, max_pages + 1):
                            params = {"key": self.settings.rawg_api_key, **base_params, "page": page}
                            try:
                                resp = await client.get("https://api.rawg.io/api/games", params=params)
                                if resp.status_code == 404:
                                    break
                                resp.raise_for_status()
                                data = resp.json()
                            except Exception as exc:
                                logger.warning("RAWG bucket %s page %d error: %s", label, page, exc)
                                break

                            results = data.get("results") or []
                            if not results:
                                break

                            page_batch: list[dict[str, Any]] = []
                            for item in results:
                                slug = str(item.get("slug") or "").strip()
                                name = str(item.get("name") or "").strip()
                                norm_name = re.sub(r"[^a-z0-9]+", "", name.lower())
                                if not slug or slug in seen_slugs or slug in curated_slugs or norm_name in curated_norm:
                                    continue
                                rec = self._convert_rawg_item(item, rank_cursor, force_platform=force_pf)
                                if not rec:
                                    continue
                                seen_slugs.add(slug)
                                page_batch.append(rec)
                                rank_cursor += 1
                                upserted += 1
                            if page_batch:
                                await asyncio.to_thread(self.db.upsert_catalog_batch, page_batch)

                            if not data.get("next"):
                                break

                self.last_status = {
                    "syncing": False,
                    "translating": self.translating,
                    "last_sync_at": time.time(),
                    "last_added": upserted,
                    "last_error": "",
                    "phase": "入库完成，后台持续中文化...",
                }
                self.db.set_cache("rawg_sync_status", self.last_status)
                # 立刻唤醒后台全量翻译协程
                self._translate_wake.set()
                return self.get_status()

            except Exception as exc:
                logger.exception("RAWG sync failed: %s", exc)
                self.last_status["syncing"] = False
                self.last_status["last_error"] = str(exc)
                self.last_status["phase"] = "同步失败"
                self.db.set_cache("rawg_sync_status", self.last_status)
                raise
            finally:
                self.syncing = False

    async def _translate_batch(self, client: httpx.AsyncClient, batch: list[dict[str, Any]]) -> int:
        payload_items = [
            {
                "slug": g["slug"],
                "name": g["subtitle"] or g["title"],
                "platform": g["platform"],
                "released": g.get("released") or str(g.get("year") or ""),
                "genres": g["genres"],
            }
            for g in batch
        ]
        prompt = (
            "你是资深中文主机游戏编辑。请为以下每款 PlayStation 游戏生成：\n"
            "1. title：大陆/港台玩家最常用的标准简体中文译名（不要加书名号）；\n"
            "2. summary：45~75字生动准确的中文游戏简介；\n"
            "3. highlights：2~3个简短中文亮点标签（每个2~6字）；\n"
            "4. size_hint：大约硬盘占用参考（如 ~60 GB）；\n"
            "5. aliases：2~5个玩家常搜的中文昵称/简称/英文缩写（如 GTA6、老头环、大表哥2、老滚5、FF7、RE4、P5R、黑猴）。\n"
            "只输出纯 JSON 对象，格式：{\"items\":[{\"slug\":\"...\",\"title\":\"...\",\"summary\":\"...\",\"highlights\":[\"...\"],\"size_hint\":\"...\",\"aliases\":[\"...\"]}]}\n"
            f"输入：{json.dumps(payload_items, ensure_ascii=False)}"
        )

        for attempt in range(2):
            try:
                r = await client.post(
                    f"{self.settings.translate_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.settings.translate_api_key}"},
                    json={
                        "model": self.settings.translate_model,
                        "temperature": 0.25,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                )
                r.raise_for_status()
                content = r.json()["choices"][0]["message"]["content"]
                parsed = extract_json_object(content)
                rows = parsed.get("items") or []
                batch_rows: list[tuple[str, str, str, list[str], str, list[str]]] = []
                for row in rows:
                    sl = str(row.get("slug") or "").strip()
                    zh_title = str(row.get("title") or "").strip().strip("《》\"' ")
                    zh_sum = str(row.get("summary") or "").strip()
                    hls = [str(x).strip() for x in (row.get("highlights") or []) if str(x).strip()][:3]
                    sh = str(row.get("size_hint") or "").strip()
                    als = [str(x).strip() for x in (row.get("aliases") or []) if str(x).strip()][:8]
                    if sl and zh_title and zh_sum:
                        batch_rows.append((sl, zh_title, zh_sum, hls, sh, als))
                if batch_rows:
                    cnt = await asyncio.to_thread(self.db.update_catalog_translations_batch, batch_rows)
                    if cnt > 0:
                        return cnt
            except Exception as exc:
                logger.warning("Translate batch attempt %d failed: %s", attempt + 1, exc)
                await asyncio.sleep(2.0 * (attempt + 1))
        return 0

    async def _translation_loop(self) -> None:
        """策略 B 后台持续中文化协程：3 并发把全部未翻译游戏翻成中文并永久写进 SQLite。"""
        await asyncio.sleep(4)
        while True:
            try:
                if not self.settings.translate_api_key:
                    await asyncio.sleep(60)
                    continue

                pending = self.db.list_untranslated_catalog(limit=45)
                if not pending:
                    # 全部翻译完毕后，顺手给热门前 240 款缺少别名的游戏补全玩家昵称
                    missing_al = self.db.list_games_missing_aliases(limit=60)
                    if missing_al:
                        self.translating = True
                        self.last_status["phase"] = f"正在补全热门游戏昵称别名..."
                        await self._fill_aliases_batches(missing_al)
                        await asyncio.sleep(1.0)
                        continue
                    self.translating = False
                    if self.last_status.get("phase", "").startswith("正在中文化"):
                        self.last_status["phase"] = "全量中文化已完成"
                        self.db.set_cache("rawg_sync_status", self.last_status)
                    try:
                        await asyncio.wait_for(self._translate_wake.wait(), timeout=120.0)
                    except asyncio.TimeoutError:
                        pass
                    self._translate_wake.clear()
                    continue

                self.translating = True
                stats = self.db.catalog_stats()
                self.last_status["phase"] = f"正在中文化 ({stats['translated']}/{stats['total']})..."

                chunks = [pending[i : i + 15] for i in range(0, len(pending), 15)]
                async with httpx.AsyncClient(timeout=65.0) as client:
                    results = await asyncio.gather(
                        *(self._translate_batch(client, ch) for ch in chunks),
                        return_exceptions=True,
                    )
                done_now = sum(x for x in results if isinstance(x, int))
                if done_now == 0:
                    # 防止失败时死循环刷接口
                    await asyncio.sleep(20.0)
                else:
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Translation loop error: %s", exc)
                self.translating = False
                await asyncio.sleep(15.0)

    async def _fill_aliases_batches(self, games: list[dict[str, Any]]) -> int:
        chunks = [games[i : i + 20] for i in range(0, len(games), 20)]
        total = 0
        async with httpx.AsyncClient(timeout=50.0) as client:
            for ch in chunks:
                items = [{"slug": g["slug"], "title": g["title"], "subtitle": g["subtitle"]} for g in ch]
                prompt = (
                    "请为以下每款游戏补充 2~4 个玩家常搜的中文昵称、简称或英文缩写（例如 GTA5、老滚5、大表哥2、生化4、FF7、P5R、魂3、怪猎、刺客信条等；没有知名昵称则给英文首字母缩写或简短中文名）。\n"
                    "只输出纯 JSON：{\"items\":[{\"slug\":\"...\",\"aliases\":[\"...\"]}]}\n"
                    f"输入：{json.dumps(items, ensure_ascii=False)}"
                )
                try:
                    r = await client.post(
                        f"{self.settings.translate_base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {self.settings.translate_api_key}"},
                        json={
                            "model": self.settings.translate_model,
                            "temperature": 0.2,
                            "messages": [{"role": "user", "content": prompt}],
                        },
                    )
                    r.raise_for_status()
                    parsed = extract_json_object(r.json()["choices"][0]["message"]["content"])
                    rows = []
                    for row in parsed.get("items") or []:
                        sl = str(row.get("slug") or "").strip()
                        als = [str(x).strip() for x in (row.get("aliases") or []) if str(x).strip()]
                        if sl:
                            rows.append((sl, als or [sl]))
                    if rows:
                        total += await asyncio.to_thread(self.db.update_catalog_aliases_batch, rows)
                except Exception as exc:
                    logger.warning("Alias backfill batch failed: %s", exc)
        return total

    async def search_rawg_and_import(self, query: str) -> list[dict[str, Any]]:
        """当本地未搜到时，支持中文自动转英文并实时搜 RAWG 入库+立刻中文化。"""
        q = (query or "").strip()
        if not q or not self.settings.rawg_api_key:
            return []

        search_term = q
        # 如果包含中文且配置了翻译模型，先把中文游戏名转英文用于 RAWG 搜索
        if re.search(r"[\u4e00-\u9fff]", q) and self.settings.translate_api_key:
            try:
                async with httpx.AsyncClient(timeout=15.0) as c:
                    r = await c.post(
                        f"{self.settings.translate_base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {self.settings.translate_api_key}"},
                        json={
                            "model": self.settings.translate_model,
                            "temperature": 0.1,
                            "messages": [
                                {
                                    "role": "user",
                                    "content": f"把主机游戏中文名「{q}」翻译为最准确的英文官方原名，只输出英文名本身，不要任何解释和标点。",
                                }
                            ],
                        },
                    )
                    if r.status_code == 200:
                        en = r.json()["choices"][0]["message"]["content"].strip().strip('"\'《》')
                        if en and len(en) < 80:
                            search_term = en
            except Exception:
                pass

        imported: list[dict[str, Any]] = []
        async with self._rawg_client(timeout=18.0) as client:
            resp = await client.get(
                "https://api.rawg.io/api/games",
                params={"key": self.settings.rawg_api_key, "search": search_term, "platforms": "187,18", "page_size": 6},
            )
            resp.raise_for_status()
            items = resp.json().get("results") or []
            if not items:
                resp2 = await client.get(
                    "https://api.rawg.io/api/games",
                    params={"key": self.settings.rawg_api_key, "search": search_term, "page_size": 4},
                )
                resp2.raise_for_status()
                items = resp2.json().get("results") or []

            for idx, it in enumerate(items):
                rec = self._convert_rawg_item(it, 2000 + idx)
                if not rec:
                    continue
                self.db.upsert_catalog_game(rec)
                imported.append(rec)

        if imported and self.settings.translate_api_key:
            async with httpx.AsyncClient(timeout=40.0) as client:
                await self._translate_batch(client, imported)

        return [g for it in imported if (g := self.db.get_catalog_game(it["slug"])) is not None]
