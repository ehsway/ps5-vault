from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .db import VaultDB
from .search_engine import norm_compact, score_game_match

logger = logging.getLogger("ps5_vault.pkg_enricher")

NOISE_PREFIX_RE = re.compile(
    r"^(?:【[^】]{1,20}】|\[[^\]]{1,20}\]|\([^)]{1,20}\)|(?:PPSA|CUSA|NPWR|PCAS|PCJS|ELAS)\d{5}|PS[45]|FPKG|PKG)[\s\-_—]+",
    re.IGNORECASE,
)
NOISE_SUFFIX_RE = re.compile(
    r"[\s\-_—]+(?:大波哥|奥德彪|整合版|本体|补丁|升级补丁|DLC|FPKG|PKG|PS5|PS4|v?\d+(?:\.\d+)*|A\d{4}|V\d{4})$",
    re.IGNORECASE,
)
CONTENT_ID_STEM_RE = re.compile(r"^[A-Z]{2}\d{4}-((?:PPSA|CUSA)\d{5})_\d{2}-", re.IGNORECASE)

# 官方库尚未收录的少量热门新作兜底映射（避免 404 时无法识名）
KNOWN_TITLE_ID_FALLBACKS: dict[str, tuple[str, str]] = {
    "PPSA38500": ("侠盗猎车手6", "Grand Theft Auto VI"),
    "PPSA01547": ("侠盗猎车手6", "Grand Theft Auto VI"),
    "PPSA26344": ("羊蹄山之魂", "Ghost of Yotei"),
}


def safe_filename_part(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f《》]+', "", name).strip(" ._-")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:72]


def clean_pkg_stem(stem: str) -> str:
    s = stem.strip()
    if CONTENT_ID_STEM_RE.match(s):
        return ""
    # 剥离已有的角色标签（如 _[DLC]、_[DLC-XXX]、_[补丁-v1.0]），防止重复拼接
    s = re.sub(r"[\s_-]*\[(?:DLC|补丁|本体)(?:-[^\]]+)?\]", "", s, flags=re.IGNORECASE).strip(" -_—")
    # 兼容场景/发布组点分隔命名，如 Ghost.of.Yotei.Complete.Edition.DLC.Unlocker.PS5-DUPLEX
    if "." in s and " " not in s and not re.search(r"[\u4e00-\u9fff]", s):
        s = re.sub(r"\.(?:Complete|Deluxe|Ultimate|Definitive|Edition|DLC|Unlocker|Patch|Update|PS5|PS4|FPKG|DUPLEX|PROSPERO|Backport).*$", "", s, flags=re.IGNORECASE)
        s = s.replace(".", " ").strip()
    prev = None
    while s != prev:
        prev = s
        s = NOISE_PREFIX_RE.sub("", s).strip(" -_—")
        s = NOISE_SUFFIX_RE.sub("", s).strip(" -_—")
    return safe_filename_part(s)


def _lookup_title_id_authoritative(title_id: str, settings: Settings) -> str:
    """查询公开的 PS5(prosperopatches) / PS4(orbispatches) Title ID 官方真名数据库。"""
    tid = (title_id or "").upper().strip()
    if tid.startswith("PPSA"):
        url = f"https://prosperopatches.com/{tid}"
    elif tid.startswith("CUSA"):
        url = f"https://orbispatches.com/{tid}"
    else:
        return ""
    kwargs: dict[str, Any] = {"timeout": 12.0, "follow_redirects": True, "trust_env": False}
    if settings.rawg_proxy:
        kwargs["proxy"] = settings.rawg_proxy
    try:
        with httpx.Client(**kwargs) as c:
            r = c.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                return ""
            m = re.search(r"<title>\s*([^<]+?)\s*</title>", r.text, re.IGNORECASE)
            if not m:
                return ""
            raw_t = m.group(1).strip()
            # 格式通常为 "PPSA15973: 真・三國無双 ORIGINS" 或 "CUSA07408: God of War"
            if ":" in raw_t:
                left, right = raw_t.split(":", 1)
                if tid in left.upper():
                    raw_t = right.strip()
            raw_t = re.sub(r"\s*[-|–]\s*(PROSPERO|ORBIS)Patches.*$", "", raw_t, flags=re.IGNORECASE).strip()
            if raw_t and tid not in raw_t.upper() and "not found" not in raw_t.lower():
                return raw_t
    except Exception as exc:
        logger.warning("Authoritative Title ID lookup failed for %s: %s", tid, exc)
    return ""


def _normalize_title_via_llm(raw_official_name: str, title_id: str, settings: Settings) -> dict[str, str]:
    """将官方日/繁/英文原名标准化为简体中文名与英文名。严禁在无官方原名时让模型凭编号盲猜（防幻觉错名）。"""
    if not raw_official_name:
        return {}
    if not settings.translate_api_key:
        return {"zh_title": safe_filename_part(raw_official_name), "en_title": ""}
    prompt = (
        f"PlayStation 游戏 `{title_id}` 的官方名称是「{raw_official_name}」。\n"
        "请输出它的大陆玩家最常用标准简体中文名和官方英文名。\n"
        "只输出纯 JSON：{\"known\": true, \"zh_title\": \"简体中文名\", \"en_title\": \"English Title\"}。"
    )
    try:
        with httpx.Client(trust_env=False, timeout=20.0) as c:
            r = c.post(
                f"{settings.translate_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.translate_api_key}"},
                json={
                    "model": settings.translate_model,
                    "temperature": 0.1,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"].strip()
            s = text.find("{")
            e = text.rfind("}")
            if s != -1 and e > s:
                data = json.loads(text[s : e + 1])
                if data.get("known") and data.get("zh_title"):
                    return {
                        "zh_title": safe_filename_part(str(data["zh_title"])),
                        "en_title": str(data.get("en_title") or "").strip(),
                    }
    except Exception as exc:
        logger.warning("LLM title normalize failed for %s: %s", title_id, exc)
    return {"zh_title": safe_filename_part(raw_official_name), "en_title": ""} if raw_official_name else {}


def _match_catalog_game(
    title_id: str,
    candidate_names: list[str],
    catalog_games: list[dict[str, Any]],
) -> dict[str, Any] | None:
    ut = (title_id or "").upper()
    if ut:
        for g in catalog_games:
            if ut in [t.upper() for t in (g.get("title_ids") or [])]:
                return g

    # 1) 优先精确匹配（已折叠重音符如 ō -> o），避免主作被同名派生/副标题条目抢走
    exact_norms = [norm_compact(n) for n in candidate_names if len(norm_compact(n)) >= 3]
    if exact_norms:
        exact_hits: list[tuple[int, dict[str, Any]]] = []
        for g in catalog_games:
            t_norm = norm_compact(g.get("title") or "")
            s_norm = norm_compact(g.get("subtitle") or "")
            sl_norm = norm_compact(g.get("slug") or "")
            for qn in exact_norms:
                if qn and (qn == t_norm or qn == s_norm or qn == sl_norm):
                    prio = (2 if g.get("source") == "curated" else 0) + (1 if g.get("platform") == "PS5" else 0)
                    exact_hits.append((prio, g))
                    break
        if exact_hits:
            exact_hits.sort(key=lambda x: (-x[0], -int(x[1].get("added_count") or 0)))
            return exact_hits[0][1]

    best_game = None
    best_sc = 0.0
    for name in candidate_names:
        q = (name or "").strip()
        if len(q) < 2:
            continue
        for g in catalog_games:
            sc, _ = score_game_match(g, q)
            if sc > best_sc:
                best_sc = sc
                best_game = g
    # 高置信度才绑定图鉴封面，避免误配
    if best_game and best_sc >= 660.0:
        return best_game
    return None


def resolve_pkg_metadata(
    title_id: str,
    raw_stem: str,
    db: VaultDB,
    settings: Settings,
    catalog_games: list[dict[str, Any]],
) -> dict[str, str]:
    """返回 {display_name, cover_slug, matched_title_id}。"""
    tid = (title_id or "").upper().strip()
    cleaned_stem = clean_pkg_stem(raw_stem)
    cache_key = f"pkg_resolve:{tid or cleaned_stem or raw_stem}"
    cached = db.get_cache(cache_key)
    if cached and isinstance(cached[0], dict) and cached[0].get("display_name"):
        return cached[0]

    candidates: list[str] = []
    if cleaned_stem:
        candidates.append(cleaned_stem)

    matched: dict[str, Any] | None = None
    zh_title = ""
    en_title = ""

    # 0) 已知权威 Title ID 兜底表最高优先，防止旧错误文件名反客为主
    if tid and tid in KNOWN_TITLE_ID_FALLBACKS:
        zh_title, en_title = KNOWN_TITLE_ID_FALLBACKS[tid]
        matched = _match_catalog_game(tid, [zh_title, en_title], catalog_games)
        if matched:
            zh_title = matched["title"]
            en_title = matched.get("subtitle") or en_title
    else:
        # 1) 尝试直接匹配图鉴（优先 Title ID，其次文件名）
        matched = _match_catalog_game(tid, candidates, catalog_games)
        if matched:
            zh_title = matched["title"]
            en_title = matched.get("subtitle") or ""
        elif tid:
            # 2) 查官方 Title ID 数据库 (prosperopatches/orbispatches)，再交模型转为标准简体中文名
            official_raw = _lookup_title_id_authoritative(tid, settings)
            llm_res = _normalize_title_via_llm(official_raw, tid, settings)
            if llm_res:
                zh_title = llm_res.get("zh_title", "")
                en_title = llm_res.get("en_title", "")
                matched = _match_catalog_game(tid, [zh_title, en_title, official_raw, *candidates], catalog_games)
                has_zh = bool(re.search(r"[\u4e00-\u9fff]", zh_title))
                if matched and (not zh_title or not has_zh):
                    zh_title = matched["title"]

    # 若匹配到图鉴且有 title_id，把该 title_id 反向补充进图鉴条目，实现图鉴页自动标「NAS 已有」
    if matched and tid:
        existing_tids = [t.upper() for t in (matched.get("title_ids") or [])]
        if tid not in existing_tids:
            new_tids = existing_tids + [tid]
            db.upsert_catalog_game({**matched, "title_ids": new_tids}, overwrite_curated=True)

    display_name = zh_title or cleaned_stem or raw_stem
    result = {
        "display_name": safe_filename_part(display_name) or raw_stem,
        "cover_slug": matched["slug"] if matched else "",
        "en_title": en_title,
    }
    # 有效识别到中文名、封面，或已查询过 Title ID 兜底到清洗后的本地名时均缓存，避免每次启动重复查询未知自制编号
    if zh_title or result["cover_slug"] or (tid and cleaned_stem):
        db.set_cache(cache_key, result)
    return result


def detect_pkg_role_tag(raw_stem: str, size_bytes: int, content_id: str = "") -> str:
    """区分同 Title ID 下的本体 / 升级补丁 / DLC，避免重命名后混在一起（幂等）。"""
    s = raw_stem or ""
    m_existing = re.search(r"(\[(?:DLC(?:-[^\]]+)?|补丁(?:-[^\]]+)?|本体(?:-[^\]]+)?)\])", s)
    if m_existing:
        # 若已有粗粒度 [DLC] 且此时识别到了具体 content_id，升级为更明确的 [DLC-XXX]
        existing_tag = m_existing.group(1)
        if existing_tag != "[DLC]" or not content_id:
            return existing_tag
    low = s.lower()
    # 1) 小体积 (<50MB) 且含典型 DLC / ContentID 后缀
    if 0 < size_bytes < 50 * 1024 * 1024:
        m_cid = re.search(r"(?:EP|UP|HP|JP)\d{4}-(?:PPSA|CUSA)\d{5}_\d{2}-([A-Za-z0-9]+)", content_id or s, re.IGNORECASE)
        if m_cid:
            tag = m_cid.group(1).lstrip("0") or m_cid.group(1)
            return f"[DLC-{tag[:18]}]"
        if any(k in low for k in ("dlc", "preorder", "pack", "bonus", "extra", "story", "costume", "addon", "unlocker")):
            return "[DLC]"
    # 2) 升级补丁（含 patch/update 或版本号且体积 <50GB）
    m_ver = re.search(r"(v\d{1,2}\.\d{2,3}(?:\.\d{1,3})?)", s, re.IGNORECASE)
    if any(k in low for k in ("patch", "update", "fix", "backport")) and (size_bytes == 0 or size_bytes < 50 * 1024 * 1024 * 1024):
        ver_str = f"-{m_ver.group(1)}" if m_ver else ""
        return f"[补丁{ver_str}]"
    # 3) 本体带明确版本号（如 [v01.002]）
    if m_ver and size_bytes >= 5 * 1024 * 1024 * 1024:
        return f"[本体-{m_ver.group(1)}]"
    return ""


def unique_pkg_path(pkg_dir: Path, desired_name: str, current_path: Path) -> Path:
    cand = pkg_dir / desired_name
    if cand == current_path or not cand.exists():
        return cand
    p = Path(desired_name)
    idx = 2
    while True:
        alt = pkg_dir / f"{p.stem}_{idx}{p.suffix}"
        if alt == current_path or not alt.exists():
            return alt
        idx += 1


def _fetch_global_rawg_cover(title_name: str, item_id: str, settings: Settings) -> str:
    """全平台 RAWG 兜底搜封面（支持 NS/PC/任意跨平台游戏名），下载缓存到 icons_dir 返回文件名。"""
    if not settings.rawg_api_key or not title_name:
        return ""
    search_terms: list[str] = []
    if re.search(r"[\u4e00-\u9fff]", title_name) and settings.translate_api_key:
        try:
            with httpx.Client(trust_env=False, timeout=15.0) as c:
                r = c.post(
                    f"{settings.translate_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {settings.translate_api_key}"},
                    json={
                        "model": settings.translate_model,
                        "temperature": 0.1,
                        "messages": [
                            {
                                "role": "user",
                                "content": (
                                    f"请将游戏中文名「{title_name}」转为 1~2 个最适合在 RAWG 游戏库搜到的英文名"
                                    "（第1个写完整英文名，第2个写系列英文名如 Fire Emblem）。"
                                    "只输出纯 JSON：{\"queries\": [\"Full English Name\", \"Series Name\"]}"
                                ),
                            }
                        ],
                    },
                )
                if r.status_code == 200:
                    txt = r.json()["choices"][0]["message"]["content"]
                    s, e = txt.find("{"), txt.rfind("}")
                    if s != -1 and e > s:
                        qs = json.loads(txt[s : e + 1]).get("queries") or []
                        search_terms.extend([str(x).strip() for x in qs if str(x).strip()])
        except Exception as exc:
            logger.warning("LLM global cover query translate failed: %s", exc)
    if not search_terms:
        search_terms = [title_name]

    kwargs: dict[str, Any] = {"timeout": 15.0, "follow_redirects": True, "trust_env": False}
    if settings.rawg_proxy:
        kwargs["proxy"] = settings.rawg_proxy
    try:
        with httpx.Client(**kwargs) as c:
            img_url = ""
            for term in search_terms[:2]:
                resp = c.get(
                    "https://api.rawg.io/api/games",
                    params={"key": settings.rawg_api_key, "search": term, "page_size": 5},
                )
                if resp.status_code != 200:
                    continue
                for g in resp.json().get("results") or []:
                    if g.get("background_image"):
                        img_url = str(g["background_image"])
                        break
                if img_url:
                    break
            if not img_url:
                return ""
            ir = c.get(img_url, headers={"User-Agent": "Mozilla/5.0"})
            if ir.status_code == 200 and len(ir.content) > 2048:
                ext = ".png" if ir.content[:4] == b"\x89PNG" else ".jpg"
                fname = f"vault_{item_id}{ext}"
                dst = settings.icons_dir / fname
                dst.write_bytes(ir.content)
                return fname
    except Exception as exc:
        logger.warning("Global RAWG cover fetch failed for %s: %s", title_name, exc)
    return ""


def enrich_and_rename_vault_items(
    items: list[dict[str, Any]],
    data_root: Path,
    db: VaultDB,
    settings: Settings,
    rename_pkg_files: bool = True,
) -> list[dict[str, Any]]:
    catalog_games = db.list_catalog_games()
    updated: list[dict[str, Any]] = []

    for it in items:
        item = dict(it)
        custom_cached = db.get_cache(f"vault_custom:{item['rel_path']}")
        custom = custom_cached[0] if custom_cached and isinstance(custom_cached[0], dict) else {}

        if custom.get("title_name"):
            item["title_name"] = custom["title_name"]
        if custom.get("icon_file"):
            item["icon_file"] = custom["icon_file"]

        if item["item_type"] == "pkg" and not custom.get("locked"):
            abs_fp = data_root / item["rel_path"]
            if not abs_fp.is_file():
                continue
            info = resolve_pkg_metadata(item.get("title_id", ""), abs_fp.stem, db, settings, catalog_games)
            role_tag = detect_pkg_role_tag(abs_fp.stem, int(item.get("size_bytes") or 0), item.get("content_id", ""))
            base_disp = custom.get("title_name") or info["display_name"]
            disp = f"{base_disp} {role_tag}".strip() if (role_tag and role_tag not in base_disp) else base_disp
            if disp:
                item["title_name"] = disp
            if info.get("cover_slug") and not item.get("icon_file"):
                item["icon_file"] = f"catalog:{info['cover_slug']}"

            if rename_pkg_files and base_disp and not custom.get("title_name"):
                tid = (item.get("title_id") or "").upper()
                suffix_part = f"_{role_tag}" if role_tag else ""
                target_name = f"{tid}_{base_disp}{suffix_part}.pkg" if tid else f"{base_disp}{suffix_part}.pkg"
                if abs_fp.name != target_name:
                    new_fp = unique_pkg_path(abs_fp.parent, target_name, abs_fp)
                    if new_fp != abs_fp:
                        try:
                            shutil.move(str(abs_fp), str(new_fp))
                            new_rel = new_fp.relative_to(data_root).as_posix()
                            item["rel_path"] = new_rel
                            from .metadata import make_item_id

                            item["id"] = make_item_id(new_rel)
                            logger.info("Renamed PKG: %s -> %s", abs_fp.name, new_fp.name)
                        except OSError as exc:
                            logger.warning("Failed to rename PKG %s: %s", abs_fp.name, exc)
        elif not item.get("icon_file"):
            matched = _match_catalog_game(item.get("title_id", ""), [item.get("title_name", "")], catalog_games)
            if matched:
                item["icon_file"] = f"catalog:{matched['slug']}"

        # 兜底：若仍无封面（例如 NS 移植包不在 PS 图鉴里），全平台 RAWG 自动补图一次并缓存
        if not item.get("icon_file"):
            fb_key = f"vault_global_cover:{item['id']}"
            fb_cached = db.get_cache(fb_key)
            if fb_cached is not None:
                if fb_cached[0]:
                    item["icon_file"] = str(fb_cached[0])
            else:
                fname = _fetch_global_rawg_cover(item.get("title_name", ""), item["id"], settings)
                db.set_cache(fb_key, fname)
                if fname:
                    item["icon_file"] = fname

        updated.append(item)

    return updated
