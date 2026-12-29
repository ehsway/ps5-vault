from __future__ import annotations

import asyncio
import base64
import logging
import re
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from .auth import AuthManager, LOGIN_HTML, SESSION_COOKIE, SESSION_TTL
from .baidu_inspector import get_cached_inspect_briefs, inspect_baidu_directory
from .baidu_pan import BaiduPanManager
from .config import settings
from .db import VaultDB
from .inbox_worker import InboxWorker
from .metadata import make_item_id, scan_vault_directory
from .mock_ps5 import build_mock_router
from .pkg_enricher import enrich_and_rename_vault_items, safe_filename_part, unique_pkg_path
from .ps5_bridge import PS5Bridge
from .rawg_sync import RawgSyncService
from .search_engine import score_game_match

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

db = VaultDB(settings.db_path)
bridge = PS5Bridge(settings, db)
auth = AuthManager(
    password=settings.auth_password,
    state_dir=settings.state_dir,
    public_host=settings.public_host,
    trust_lan_bypass=settings.trust_lan_bypass,
    frpc_host=settings.frpc_host,
)
rawg_sync = RawgSyncService(settings, db)


def refresh_vault_index() -> list[dict[str, Any]]:
    items = scan_vault_directory(settings.data_root, settings.icons_dir)
    items = enrich_and_rename_vault_items(items, settings.data_root, db, settings, rename_pkg_files=True)
    db.replace_vault_items(items)
    return db.list_vault_items()


inbox_worker = InboxWorker(settings, db, on_library_changed=refresh_vault_index)
baidu_pan = BaiduPanManager(
    settings,
    db,
    on_downloaded_to_inbox=lambda: inbox_worker.trigger_scan(clear_failed=False),
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    rawg_sync.seed_curated()
    refresh_vault_index()
    inbox_worker.start()
    baidu_pan.start()
    rawg_sync.start_background_loop()
    yield
    await rawg_sync.stop()
    baidu_pan.stop()
    inbox_worker.stop()


app = FastAPI(title="PS5 Vault Manager", version="0.2.0", lifespan=lifespan)

PUBLIC_EXEMPT_PATHS = {"/login", "/healthz", "/api/auth/login", "/api/auth/logout", "/api/auth/me"}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/mock-smp"):
        client_ip = request.client.host if request.client else ""
        if client_ip not in ("127.0.0.1", "::1"):
            return JSONResponse({"detail": "Forbidden"}, status_code=403)
        return await call_next(request)

    if path in PUBLIC_EXEMPT_PATHS or auth.is_authenticated(request):
        return await call_next(request)

    if path.startswith("/api/"):
        return JSONResponse({"detail": "请先登录"}, status_code=401)
    return RedirectResponse(url="/login", status_code=302)


if settings.enable_mock:
    app.include_router(build_mock_router())

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class LoginRequest(BaseModel):
    password: str


class InstallRequest(BaseModel):
    destination_dir: str = ""
    queue_if_offline: bool = True


class ConfigPatch(BaseModel):
    ps5_mode: str | None = None
    ps5_ip: str | None = None
    ps5_port: int | None = None
    smb_alias: str | None = None
    ps5_default_dest: str | None = None


class VaultEditReq(BaseModel):
    title_name: str = ""
    cover_url: str = ""
    cover_data_url: str = ""
    rename_file: bool = False


class TitleAction(BaseModel):
    title_id: str


class BaiduLoginReq(BaseModel):
    cookies: str = ""
    bduss: str = ""
    stoken: str = ""


class BaiduDownloadReq(BaseModel):
    paths: list[str]
    merge: bool = False
    label: str = ""


class VaultGroupInstallReq(BaseModel):
    item_ids: list[str]
    destination_dir: str = ""
    queue_if_offline: bool = True


class VaultGroupDeleteReq(BaseModel):
    item_ids: list[str]


class BaiduTransferReq(BaseModel):
    share_text: str
    extract_code: str = ""
    auto_download: bool = True


class BaiduInspectReq(BaseModel):
    path: str
    force: bool = False


class BaiduSettingsReq(BaseModel):
    remote_dir: str | None = None
    auto_sync: bool | None = None
    delete_remote_after_download: bool | None = None
    parallel: int | None = None
    mode: str | None = None


@app.get("/healthz")
async def healthz() -> dict[str, bool]:
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> Response:
    if auth.is_authenticated(request):
        return RedirectResponse(url="/", status_code=302)
    return HTMLResponse(LOGIN_HTML)


@app.get("/api/auth/me")
async def auth_me(request: Request) -> dict[str, Any]:
    return {
        "enabled": auth.enabled,
        "is_public": auth.is_public_request(request),
        "authenticated": auth.is_authenticated(request),
    }


@app.post("/api/auth/login")
async def auth_login(req: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    key = auth.client_key(request)
    if not auth.check_rate_limit(key):
        raise HTTPException(status_code=429, detail="密码错误次数过多，请 5 分钟后再试")
    if not auth.verify_password(req.password):
        auth.record_failure(key)
        raise HTTPException(status_code=401, detail="密码错误")
    auth.clear_failures(key)
    token = auth.mint_cookie()
    is_https = request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https"
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )
    return {"ok": True}


@app.post("/api/auth/logout")
async def auth_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def index_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/icons/{filename}")
async def get_icon(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    fp = settings.icons_dir / safe_name
    if not fp.is_file():
        raise HTTPException(status_code=404, detail="Icon not found")
    return FileResponse(fp)


@app.get("/api/catalog/cover/{slug}")
async def get_catalog_cover(slug: str) -> FileResponse:
    safe_slug = Path(slug).name
    game = db.get_catalog_game(safe_slug)
    if not game or not game.get("cover_url"):
        raise HTTPException(status_code=404, detail="Cover not found")
    dst = settings.covers_dir / f"{safe_slug}.jpg"
    if not dst.is_file() or dst.stat().st_size < 1024:
        kwargs: dict[str, Any] = {"timeout": 15.0, "follow_redirects": True}
        if settings.rawg_proxy:
            kwargs["proxy"] = settings.rawg_proxy
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.get(game["cover_url"], headers={"User-Agent": "Mozilla/5.0"})
                r.raise_for_status()
                tmp = settings.covers_dir / f".{safe_slug}.tmp"
                tmp.write_bytes(r.content)
                tmp.replace(dst)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"封面拉取失败: {exc}")
    return FileResponse(
        dst,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=2592000"},
    )


@app.get("/api/catalog")
async def get_catalog(
    q: str = "",
    platform: str = "ALL",
    genre: str = "ALL",
    scope: str = "ALL",
    sort: str = "heat",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=36, ge=12, le=100),
) -> dict[str, Any]:
    vault_items = db.list_vault_items()
    ps5_bundle = await bridge.get_ps5_games()
    wishlist = db.list_wishlist()

    vault_by_tid: dict[str, dict[str, Any]] = {}
    for it in vault_items:
        tid = (it.get("title_id") or "").upper()
        if tid:
            vault_by_tid[tid] = it

    ps5_tids = {
        str(g.get("title_id") or "").upper()
        for g in ps5_bundle.get("games", [])
        if g.get("title_id")
    }

    def match_local(g: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
        matched_vault = None
        installed_ps5 = False
        for tid in g.get("title_ids", []):
            ut = tid.upper()
            if ut in ps5_tids:
                installed_ps5 = True
            if not matched_vault and ut in vault_by_tid:
                matched_vault = vault_by_tid[ut]
        if not matched_vault:
            low_title = g["title"].lower()
            low_sub = (g.get("subtitle") or "").lower()
            for it in vault_items:
                n = (it.get("title_name") or "").lower()
                if (
                    (low_title and low_title == n)
                    or (len(low_title) >= 4 and (low_title in n or (len(n) >= 4 and n in low_title)))
                    or (len(low_sub) >= 6 and low_sub in n)
                ):
                    matched_vault = it
                    break
        return installed_ps5, matched_vault

    slug_whitelist: set[str] | None = None
    if scope == "WISH":
        slug_whitelist = wishlist
    elif scope == "OWNED":
        owned: set[str] = set()
        for g in db.list_catalog_games():
            ins, mv = match_local(g)
            if ins or mv:
                owned.add(g["slug"])
        slug_whitelist = owned

    if q.strip():
        # 有搜索词时使用内存多信号模糊/别名/缩写/罗马数字引擎精准排序
        all_games = db.list_catalog_games()
        scored: list[tuple[float, str, dict[str, Any]]] = []
        for g in all_games:
            if platform in ("PS5", "PS4") and g["platform"] != platform:
                continue
            if genre and genre != "ALL" and genre not in (g.get("genres") or []):
                continue
            if slug_whitelist is not None and g["slug"] not in slug_whitelist:
                continue
            sc, hint = score_game_match(g, q)
            if sc > 0:
                scored.append((sc, hint, g))

        if sort in ("released", "year"):
            scored.sort(key=lambda x: (0 if x[2].get("released") else 1, x[2].get("released") or "", x[0]), reverse=True)
            # 上面 reverse=True 会把空日期排前，修正为显式 key
            scored.sort(
                key=lambda x: (
                    2 if not x[2].get("released") else (1 if x[2]["released"] > "2026-12-31" else 0),
                    -(int(x[2]["released"].replace("-", "")) if re.match(r"^\d{4}-\d{2}-\d{2}$", x[2].get("released") or "") else 0),
                    -x[0],
                )
            )
        elif sort == "score":
            scored.sort(key=lambda x: (-int(x[2].get("heat_score") or 0), -x[0]))
        else:
            scored.sort(key=lambda x: -x[0])

        filtered_total = len(scored)
        start = (page - 1) * page_size
        page_slice = scored[start : start + page_size]
        page_games = [{**g, "match_hint": hint} for _, hint, g in page_slice]
    else:
        page_games, filtered_total = db.query_catalog_page(
            q="",
            platform=platform,
            genre=genre,
            sort=sort,
            page=page,
            page_size=page_size,
            slug_whitelist=slug_whitelist,
        )

    enriched: list[dict[str, Any]] = []
    for g in page_games:
        installed_ps5, matched_vault = match_local(g)
        enriched.append(
            {
                **g,
                "cover_proxy": f"/api/catalog/cover/{g['slug']}",
                "wishlisted": g["slug"] in wishlist,
                "installed_on_ps5": installed_ps5,
                "vault_item_id": matched_vault["id"] if matched_vault else "",
                "vault_rel_path": matched_vault["rel_path"] if matched_vault else "",
            }
        )

    stats = db.catalog_stats()
    total_pages = max(1, (filtered_total + page_size - 1) // page_size)
    return {
        "total": stats["total"],
        "filtered_total": filtered_total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "wishlist_count": len(wishlist),
        "stats": stats,
        "genres": db.list_catalog_genres(),
        "rawg_enabled": bool(settings.rawg_api_key),
        "sync_status": rawg_sync.get_status(),
        "games": enriched,
    }


@app.get("/api/catalog/suggest")
async def suggest_catalog(
    q: str = Query(default="", max_length=80),
    limit: int = Query(default=8, ge=1, le=20),
) -> dict[str, Any]:
    text = q.strip()
    if not text:
        return {"query": "", "suggestions": []}
    games = db.list_catalog_games()
    scored: list[tuple[float, str, dict[str, Any]]] = []
    for g in games:
        sc, hint = score_game_match(g, text)
        if sc > 0:
            scored.append((sc, hint, g))
    scored.sort(key=lambda x: -x[0])
    out = []
    for _sc, hint, g in scored[:limit]:
        out.append(
            {
                "slug": g["slug"],
                "title": g["title"],
                "subtitle": g["subtitle"],
                "platform": g["platform"],
                "released": g.get("released") or str(g.get("year") or ""),
                "heat_score": g.get("heat_score", 85),
                "match_hint": hint,
                "cover_proxy": f"/api/catalog/cover/{g['slug']}",
            }
        )
    return {"query": text, "suggestions": out}


@app.post("/api/catalog/sync")
async def trigger_catalog_sync() -> dict[str, Any]:
    if not settings.rawg_api_key:
        raise HTTPException(status_code=400, detail="未配置 RAWG_API_KEY")
    if rawg_sync.syncing:
        return {"ok": True, "already_running": True, "status": rawg_sync.get_status()}
    asyncio.create_task(rawg_sync.sync_now())
    return {"ok": True, "started": True, "message": f"已开始多桶拉取 PS5 新游与热门大作，并由 {settings.translate_model} 后台全量中文化"}


@app.post("/api/catalog/search-rawg")
async def search_rawg_online(q: str = Query(..., min_length=1, max_length=80)) -> dict[str, Any]:
    try:
        items = await rawg_sync.search_rawg_and_import(q)
        return {"ok": True, "count": len(items), "games": items}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"在线搜索 RAWG 失败: {exc}")


@app.post("/api/catalog/{slug}/wishlist")
async def toggle_catalog_wishlist(slug: str) -> dict[str, Any]:
    if not db.get_catalog_game(slug):
        raise HTTPException(status_code=404, detail="未找到该游戏条目")
    added = db.toggle_wishlist(slug)
    return {"ok": True, "slug": slug, "wishlisted": added}


@app.get("/api/overview")
async def get_overview() -> dict[str, Any]:
    status = await bridge.get_status_bundle()
    ps5_games_bundle = await bridge.get_ps5_games()
    vault_items = db.list_vault_items()
    pending = db.list_pending_installs()
    inbox_jobs = db.list_inbox_jobs(limit=30)
    baidu_jobs = db.list_baidu_jobs(limit=20)
    baidu_acct = await asyncio.to_thread(baidu_pan.get_account_status, False)

    disk = shutil.disk_usage(settings.data_root)
    installed_title_ids = {
        str(g.get("title_id") or "").upper()
        for g in ps5_games_bundle["games"]
        if g.get("title_id")
    }
    pending_ids = {p["vault_item_id"] for p in pending}

    enriched_vault = []
    for it in vault_items:
        tid = (it.get("title_id") or "").upper()
        icon_f = it.get("icon_file") or ""
        if icon_f.startswith("catalog:"):
            cover_url = f"/api/catalog/cover/{icon_f.split(':', 1)[1]}"
        elif icon_f:
            cover_url = f"/api/icons/{icon_f}"
        else:
            cover_url = ""
        enriched_vault.append(
            {
                **it,
                "cover_url": cover_url,
                "installed_on_ps5": bool(tid and tid in installed_title_ids),
                "in_pending_queue": it["id"] in pending_ids,
                "smb_source": bridge.build_smb_source_path(it["rel_path"]),
            }
        )

    inbox_waiting = [
        p.name for p in sorted(settings.inbox_dir.iterdir()) if not p.name.startswith(".")
    ] if settings.inbox_dir.is_dir() else []

    active_baidu = next((j for j in baidu_jobs if j["status"] in ("running", "moving")), None)

    def _classify_item_role(it: dict[str, Any]) -> tuple[str, int]:
        name_l = f"{it.get('title_name', '')} {it.get('rel_path', '')}".lower()
        sz = int(it.get("size_bytes") or 0)
        if "[dlc" in name_l or (
            it.get("item_type") == "pkg"
            and 0 < sz < 50 * 1024 * 1024
            and any(k in name_l for k in ("dlc", "preorder", "pack", "extra", "promo", "story", "gtaplus", "savedata", "bonus"))
        ):
            return "dlc", 2
        if "[补丁" in name_l or (
            it.get("item_type") == "pkg"
            and sz < 50 * 1024 * 1024 * 1024
            and any(k in name_l for k in ("patch", "update", "onix_patched", "backport"))
        ):
            return "patch", 1
        return "base", 0

    groups_map: dict[str, list[dict[str, Any]]] = {}
    for it in enriched_vault:
        role, prio = _classify_item_role(it)
        it["pkg_role"] = role
        it["pkg_role_order"] = prio
        rel_parts = Path(it.get("rel_path") or "").parts
        it["pkg_subdir"] = rel_parts[1] if (len(rel_parts) >= 3 and rel_parts[0] == "pkg") else ""
        tid = (it.get("title_id") or "").upper().strip()
        if tid:
            gkey = f"tid:{tid}"
        elif it["pkg_subdir"] and role == "dlc":
            gkey = f"dlcdir:{it['pkg_subdir']}"
        else:
            gkey = f"id:{it['id']}"
        groups_map.setdefault(gkey, []).append(it)

    vault_groups: list[dict[str, Any]] = []
    for gkey, gitems in groups_map.items():
        gitems.sort(key=lambda x: (x["pkg_role_order"], -int(x.get("size_bytes") or 0), x.get("title_name") or ""))
        primary = gitems[0]
        raw_title = primary.get("title_name") or ""
        clean_title = re.sub(r"\s*\[(?:本体|补丁|DLC)(?:-[^\]]+)?\]\s*", "", raw_title).strip() or raw_title
        cover = next((x["cover_url"] for x in gitems if x.get("cover_url")), "")
        base_cnt = sum(1 for x in gitems if x["pkg_role"] == "base")
        patch_cnt = sum(1 for x in gitems if x["pkg_role"] == "patch")
        dlc_items = [x for x in gitems if x["pkg_role"] == "dlc"]
        dlc_cnt = len(dlc_items)

        # 检测同 Content ID 的多版本重复 DLC（PS5 同一 Content ID 不能并存，只能二选一）
        cid_buckets: dict[str, list[dict[str, Any]]] = {}
        for dit in dlc_items:
            dit["duplicate_cid_role"] = ""
            dit["duplicate_cid_count"] = 1
            cid = (dit.get("content_id") or "").upper().strip()
            if cid:
                cid_buckets.setdefault(cid, []).append(dit)
        duplicate_dlc_cnt = 0
        for cid, blist in cid_buckets.items():
            if len(blist) >= 2:
                # 优先推荐修改时间更新的版本，其余标为同 ID 备选版
                blist.sort(key=lambda x: (-float(x.get("mtime") or 0), -int(x.get("size_bytes") or 0)))
                blist[0]["duplicate_cid_role"] = "primary"
                blist[0]["duplicate_cid_count"] = len(blist)
                for alt in blist[1:]:
                    alt["duplicate_cid_role"] = "alt"
                    alt["duplicate_cid_count"] = len(blist)
                    duplicate_dlc_cnt += 1
        unique_dlc_cnt = max(0, dlc_cnt - duplicate_dlc_cnt)
        recommended_item_ids = [
            x["id"] for x in gitems if not (x["pkg_role"] == "dlc" and x.get("duplicate_cid_role") == "alt")
        ]

        # 同一游戏 / 同一文件夹的多个 DLC 聚合成 1 个独立安装项（若 ≥2 个 DLC）
        dlc_bundles: list[dict[str, Any]] = []
        if dlc_cnt >= 2:
            sub_map: dict[str, list[dict[str, Any]]] = {}
            for dit in dlc_items:
                sk = dit.get("pkg_subdir") or "__all__"
                sub_map.setdefault(sk, []).append(dit)
            for sk, dlist in sub_map.items():
                rec_dlist = [x for x in dlist if x.get("duplicate_cid_role") != "alt"]
                dup_in_bundle = len(dlist) - len(rec_dlist)
                base_name = sk if sk != "__all__" else "全部 DLC"
                if dup_in_bundle > 0 and len(rec_dlist) == 1:
                    blabel = f"{base_name}（同 Content ID · {len(dlist)} 个打包版本，装其一即可）"
                elif dup_in_bundle > 0:
                    blabel = f"{base_name}（{len(rec_dlist)} 个 DLC · 含 {dup_in_bundle} 个同 ID 备选）"
                else:
                    blabel = f"{base_name}（{len(dlist)} 个 DLC）" if sk != "__all__" else f"全部 DLC 合集（{len(dlist)} 项）"
                dlc_bundles.append(
                    {
                        "bundle_id": f"{gkey}::dlc::{sk}",
                        "label": blabel,
                        "count": len(dlist),
                        "unique_count": len(rec_dlist),
                        "duplicate_count": dup_in_bundle,
                        "has_duplicate_cid": dup_in_bundle > 0,
                        "size_bytes": sum(int(x.get("size_bytes") or 0) for x in dlist),
                        "item_ids": [x["id"] for x in dlist],
                        "recommended_item_ids": [x["id"] for x in rec_dlist],
                        "items": dlist,
                    }
                )
        vault_groups.append(
            {
                "group_id": gkey,
                "primary_item_id": primary["id"],
                "title_id": primary.get("title_id") or "",
                "title_name": clean_title,
                "platform": primary.get("platform") or "PS5",
                "item_type": primary.get("item_type") or "pkg",
                "cover_url": cover,
                "total_size_bytes": sum(int(x.get("size_bytes") or 0) for x in gitems),
                "base_count": base_cnt,
                "patch_count": patch_cnt,
                "dlc_count": dlc_cnt,
                "unique_dlc_count": unique_dlc_cnt,
                "duplicate_dlc_count": duplicate_dlc_cnt,
                "dlc_bundles": dlc_bundles,
                "file_count": len(gitems),
                "recommended_item_ids": recommended_item_ids,
                "installed_on_ps5": any(x.get("installed_on_ps5") for x in gitems),
                "in_pending_queue": any(x.get("in_pending_queue") for x in gitems),
                "latest_mtime": max((float(x.get("mtime") or 0) for x in gitems), default=0.0),
                "items": gitems,
            }
        )
    vault_groups.sort(key=lambda g: g["latest_mtime"], reverse=True)

    return {
        "nas": {
            "data_root": str(settings.data_root),
            "delete_archive_after_extract": settings.delete_archive_after_extract,
            "disk_total_bytes": disk.total,
            "disk_free_bytes": disk.free,
            "disk_used_bytes": disk.used,
            "inbox_waiting": inbox_waiting,
            "current_extract_job": inbox_worker.current_job,
        },
        "ps5": status,
        "ps5_games": ps5_games_bundle,
        "vault_items": enriched_vault,
        "vault_groups": vault_groups,
        "pending_installs": pending,
        "inbox_jobs": inbox_jobs,
        "baidu": {
            "account": baidu_acct,
            "settings": baidu_pan.get_settings(),
            "active_job": active_baidu,
            "jobs": baidu_jobs,
        },
        "rawg_sync": rawg_sync.get_status(),
        "runtime_config": bridge.get_runtime_config(),
    }


@app.post("/api/vault/scan")
async def trigger_vault_scan() -> dict[str, Any]:
    items = await asyncio.to_thread(refresh_vault_index)
    inbox_worker.trigger_scan(clear_failed=True)
    return {"ok": True, "count": len(items)}


@app.post("/api/vault/group/install")
async def install_vault_group(req: VaultGroupInstallReq) -> dict[str, Any]:
    items = [db.get_vault_item(iid) for iid in req.item_ids]
    valid = [x for x in items if x is not None]
    if not valid:
        raise HTTPException(status_code=404, detail="冷库中未找到选中项目")

    def _role_key(it: dict[str, Any]) -> tuple[int, int]:
        name_l = f"{it.get('title_name', '')} {it.get('rel_path', '')}".lower()
        sz = int(it.get("size_bytes") or 0)
        if "[dlc" in name_l or (0 < sz < 50 * 1024 * 1024 and "dlc" in name_l):
            return (2, -sz)
        if "[补丁" in name_l or (sz < 50 * 1024 * 1024 * 1024 and any(k in name_l for k in ("patch", "update"))):
            return (1, -sz)
        return (0, -sz)

    valid.sort(key=_role_key)
    first = valid[0]
    rest = valid[1:]
    try:
        res = await bridge.install_vault_item(first, destination_dir=req.destination_dir)
        db.remove_pending_install(first["id"])
        queued_on_ps5 = 0
        fallback_pending = 0
        for it in rest:
            if it["item_type"] == "pkg":
                try:
                    await bridge.enqueue_pkg_item(it)
                    db.remove_pending_install(it["id"])
                    queued_on_ps5 += 1
                    continue
                except Exception:
                    pass
            db.add_pending_install(it["id"], req.destination_dir)
            fallback_pending += 1
        all_dlc = all(_role_key(x)[0] == 2 for x in valid)
        if all_dlc and len(valid) > 1:
            msg = f"已启动 DLC 合集安装（共 {len(valid)} 项，后续 {queued_on_ps5} 项已排入 PS5 队列）"
        else:
            msg = (
                f"已按顺序启动安装（先装 {first['title_name']}"
                + (f"，后续 {queued_on_ps5} 项已排入 PS5 队列" if queued_on_ps5 else "")
                + (f"，{fallback_pending} 项已加入待装" if fallback_pending else "")
                + "）"
            )
        return {
            "ok": True,
            "queued_offline": False,
            "started": first["title_name"],
            "queued_on_ps5": queued_on_ps5,
            "fallback_pending": fallback_pending,
            "message": msg,
            **res,
        }
    except Exception as exc:
        if req.queue_if_offline:
            for it in valid:
                db.add_pending_install(it["id"], req.destination_dir)
                db.update_pending_status(it["id"], "queued", str(exc))
            return {
                "ok": True,
                "queued_offline": True,
                "message": f"PS5 当前离线，已将全套 {len(valid)} 项按顺序加入待装清单",
            }
        raise HTTPException(status_code=502, detail=f"推送到 PS5 失败: {exc}")


@app.post("/api/vault/group/delete")
async def delete_vault_group(req: VaultGroupDeleteReq) -> dict[str, Any]:
    deleted = 0
    for iid in req.item_ids:
        item = db.get_vault_item(iid)
        if not item:
            continue
        target = (settings.data_root / item["rel_path"]).resolve()
        if settings.data_root not in target.parents:
            continue
        if target.is_dir():
            shutil.rmtree(target)
        elif target.is_file():
            target.unlink()
        db.delete_vault_item(iid)
        deleted += 1
    return {"ok": True, "deleted_count": deleted}


@app.post("/api/vault/{item_id}/install")
async def install_item(item_id: str, req: InstallRequest) -> dict[str, Any]:
    item = db.get_vault_item(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="冷库中未找到该项目")

    try:
        result = await bridge.install_vault_item(item, destination_dir=req.destination_dir)
        db.remove_pending_install(item_id)
        return {"ok": True, "queued_offline": False, **result}
    except Exception as exc:
        if req.queue_if_offline:
            entry = db.add_pending_install(item_id, req.destination_dir)
            db.update_pending_status(item_id, "queued", str(exc))
            return {
                "ok": True,
                "queued_offline": True,
                "message": "PS5 当前离线或 10101 未就绪，已加入待装清单",
                "pending": entry,
            }
        raise HTTPException(status_code=502, detail=f"推送到 PS5 失败: {exc}")


@app.post("/api/vault/{item_id}/edit")
async def edit_vault_item(item_id: str, req: VaultEditReq) -> dict[str, Any]:
    item = db.get_vault_item(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="冷库中未找到该项目")

    rel_path = item["rel_path"]
    new_title = safe_filename_part(req.title_name) if req.title_name.strip() else item["title_name"]
    icon_file = item.get("icon_file") or ""

    # 1) 处理封面上传 (data:image/...;base64,...) 或外部图片 URL
    raw_img: bytes | None = None
    if req.cover_data_url.strip().startswith("data:image/"):
        try:
            _hdr, b64 = req.cover_data_url.split(",", 1)
            raw_img = base64.b64decode(b64)
            if len(raw_img) > 8 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="图片不能超过 8MB")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"图片解析失败: {exc}")
    elif req.cover_url.strip().startswith(("http://", "https://")):
        kwargs: dict[str, Any] = {"timeout": 15.0, "follow_redirects": True, "trust_env": False}
        if settings.rawg_proxy:
            kwargs["proxy"] = settings.rawg_proxy
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.get(req.cover_url.strip(), headers={"User-Agent": "Mozilla/5.0"})
                r.raise_for_status()
                raw_img = r.content
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"下载封面图片失败: {exc}")

    # 2) 可选同步重命名物理 .pkg 文件
    if req.rename_file and item["item_type"] == "pkg" and new_title:
        abs_fp = (settings.data_root / rel_path).resolve()
        if settings.data_root in abs_fp.parents and abs_fp.is_file():
            tid = (item.get("title_id") or "").upper()
            desired = f"{tid}_{new_title}.pkg" if tid else f"{new_title}.pkg"
            new_fp = unique_pkg_path(abs_fp.parent, desired, abs_fp)
            if new_fp != abs_fp:
                shutil.move(str(abs_fp), str(new_fp))
                rel_path = new_fp.relative_to(settings.data_root).as_posix()
                item_id = make_item_id(rel_path)

    if raw_img is not None:
        ext = ".png" if raw_img[:4] == b"\x89PNG" else (".webp" if raw_img[:4] == b"RIFF" else ".jpg")
        fname = f"custom_{item_id}_{int(asyncio.get_event_loop().time())}{ext}"
        (settings.icons_dir / fname).write_bytes(raw_img)
        icon_file = fname

    db.set_cache(
        f"vault_custom:{rel_path}",
        {"title_name": new_title, "icon_file": icon_file, "locked": True},
    )
    await asyncio.to_thread(refresh_vault_index)
    return {"ok": True, "title_name": new_title, "rel_path": rel_path, "icon_file": icon_file}


@app.delete("/api/vault/{item_id}")
async def delete_vault_item(item_id: str) -> dict[str, Any]:
    item = db.get_vault_item(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="冷库中未找到该项目")
    target = (settings.data_root / item["rel_path"]).resolve()
    if settings.data_root not in target.parents:
        raise HTTPException(status_code=400, detail="非法路径")
    if target.is_dir():
        shutil.rmtree(target)
    elif target.is_file():
        target.unlink()
    db.delete_vault_item(item_id)
    return {"ok": True, "deleted": item["rel_path"]}


@app.post("/api/pending/{item_id}/push")
async def push_pending_item(item_id: str) -> dict[str, Any]:
    item = db.get_vault_item(item_id)
    if not item:
        db.remove_pending_install(item_id)
        raise HTTPException(status_code=404, detail="冷库项目已不存在")
    pending_list = [p for p in db.list_pending_installs() if p["vault_item_id"] == item_id]
    dest = pending_list[0]["destination_dir"] if pending_list else ""
    try:
        res = await bridge.install_vault_item(item, destination_dir=dest)
        db.remove_pending_install(item_id)
        return {"ok": True, **res}
    except Exception as exc:
        db.update_pending_status(item_id, "failed", str(exc))
        raise HTTPException(status_code=502, detail=f"推送失败: {exc}")


@app.delete("/api/pending/{item_id}")
async def remove_pending(item_id: str) -> dict[str, Any]:
    db.remove_pending_install(item_id)
    return {"ok": True}


@app.post("/api/ps5/job/cancel")
async def cancel_ps5_job() -> dict[str, Any]:
    try:
        return await bridge.cancel_storage_job()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/ps5/uninstall")
async def uninstall_ps5_game(req: TitleAction) -> dict[str, Any]:
    try:
        return await bridge.uninstall_game(req.title_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/ps5/mount")
async def mount_ps5_game(req: TitleAction) -> dict[str, Any]:
    try:
        return await bridge.mount_game(req.title_id, True)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/ps5/unmount")
async def unmount_ps5_game(req: TitleAction) -> dict[str, Any]:
    try:
        return await bridge.mount_game(req.title_id, False)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/api/config")
async def update_config(patch: ConfigPatch) -> dict[str, Any]:
    try:
        cfg = bridge.update_runtime_config(patch.model_dump(exclude_none=True))
        return {"ok": True, "runtime_config": cfg}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---- Baidu Pan (SVIP) API ----
@app.get("/api/baidu/status")
async def baidu_status(force: bool = False) -> dict[str, Any]:
    acct = await asyncio.to_thread(baidu_pan.get_account_status, force)
    return {
        "account": acct,
        "settings": baidu_pan.get_settings(),
        "jobs": db.list_baidu_jobs(limit=30),
    }


@app.post("/api/baidu/login")
async def baidu_login(req: BaiduLoginReq) -> dict[str, Any]:
    try:
        acct = await asyncio.to_thread(
            baidu_pan.login, cookies=req.cookies, bduss=req.bduss, stoken=req.stoken
        )
        return {"ok": True, "account": acct}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/baidu/logout")
async def baidu_logout() -> dict[str, Any]:
    acct = await asyncio.to_thread(baidu_pan.logout)
    return {"ok": True, "account": acct}


@app.get("/api/baidu/ls")
async def baidu_ls(path: str = "") -> dict[str, Any]:
    try:
        res = await asyncio.to_thread(baidu_pan.list_remote_dir, path or None)
        dir_paths = [it["path"] for it in res.get("items", []) if it.get("is_dir")]
        briefs = get_cached_inspect_briefs(dir_paths, db)
        for it in res.get("items", []):
            if it.get("is_dir") and it["path"] in briefs:
                it["inspect_brief"] = briefs[it["path"]]
        # 若当前所在目录本身有缓存体检报告，也一并带上方便即时展示
        cur_p = res.get("path") or ""
        cur_cached = db.get_cache(f"baidu_inspect:{cur_p}") if cur_p else None
        if cur_cached and isinstance(cur_cached[0], dict):
            res["cached_inspect"] = {**cur_cached[0], "cached": True}
        return res
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/baidu/inspect")
async def baidu_inspect(req: BaiduInspectReq) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            inspect_baidu_directory, req.path, baidu_pan, db, settings, req.force
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"智能体检失败: {exc}")


@app.post("/api/history/clear")
async def clear_history() -> dict[str, Any]:
    res = db.clear_finished_history()
    # 同步清理 .downloading/ 下不再有活跃任务引用的残留断点目录，释放 NAS 磁盘空间
    active_dirs = {
        f"job_{j['id']}"
        for j in db.list_baidu_jobs(limit=50)
        if j["status"] in ("running", "queued", "moving")
    }
    cleaned_stage = 0
    if settings.downloading_dir.is_dir():
        for entry in settings.downloading_dir.iterdir():
            if entry.name not in active_dirs:
                try:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                    cleaned_stage += 1
                except OSError:
                    pass
    return {"ok": True, **res, "stage_cleaned": cleaned_stage}


@app.post("/api/baidu/download")
async def baidu_download(req: BaiduDownloadReq) -> dict[str, Any]:
    try:
        ids = await asyncio.to_thread(baidu_pan.enqueue_download, req.paths, req.merge, req.label)
        msg = (
            f"已合并为 1 条统一总进度任务（含 {len(req.paths)} 项）"
            if req.merge and len(req.paths) > 1
            else f"已加入高速下载队列（{len(ids)} 项）"
        )
        return {"ok": True, "job_ids": ids, "message": msg}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/baidu/transfer")
async def baidu_transfer(req: BaiduTransferReq) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            baidu_pan.transfer_share, req.share_text, req.extract_code, req.auto_download
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/baidu/cancel")
async def baidu_cancel() -> dict[str, Any]:
    cancelled = baidu_pan.cancel_active_download()
    return {"ok": True, "cancelled": cancelled}


@app.post("/api/baidu/resume/{job_id}")
async def baidu_resume(job_id: int) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(baidu_pan.resume_download, job_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/baidu/settings")
async def baidu_update_settings(req: BaiduSettingsReq) -> dict[str, Any]:
    cfg = baidu_pan.update_settings(req.model_dump(exclude_none=True))
    return {"ok": True, "settings": cfg}
