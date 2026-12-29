from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
from pathlib import Path
from typing import Any

IMAGE_EXTENSIONS = {".ffpkg", ".ffpfsc", ".exfat", ".img", ".ufs", ".pfs"}
TITLE_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])((?:PPSA|CUSA|NPWR|PCAS|PCJS|ELAS)\d{5})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
CONTENT_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Z]{2}\d{4}-(?:PPSA|CUSA|NPWR|PCAS|PCJS|ELAS)\d{5}_\d{2}-[A-Za-z0-9]{8,24})(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def make_item_id(rel_path: str) -> str:
    return hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:16]


def dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            fp = os.path.join(root, fn)
            try:
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                pass
    return total


def parse_param_json(param_path: Path) -> dict[str, str]:
    data = json.loads(param_path.read_text(encoding="utf-8", errors="ignore"))
    title_id = str(data.get("titleId") or "").strip().upper()
    content_id = str(data.get("contentId") or "").strip()
    version = str(data.get("contentVersion") or data.get("version") or "").strip()
    req_fw = str(data.get("requiredSystemSoftwareVersion") or "").strip()

    title_name = ""
    loc = data.get("localizedParameters")
    if isinstance(loc, dict):
        for lang in ("zh-Hans", "zh-Hant", "en-US", "en-GB", "ja-JP"):
            block = loc.get(lang)
            if isinstance(block, dict) and block.get("titleName"):
                title_name = str(block["titleName"]).strip()
                break
        if not title_name:
            for block in loc.values():
                if isinstance(block, dict) and block.get("titleName"):
                    title_name = str(block["titleName"]).strip()
                    break
    if not title_name:
        title_name = str(data.get("titleName") or "").strip()

    return {
        "platform": "PS5",
        "title_id": title_id,
        "content_id": content_id,
        "title_name": title_name,
        "version": version,
        "required_fw": req_fw,
    }


def parse_param_sfo(sfo_path: Path) -> dict[str, str]:
    raw = sfo_path.read_bytes()
    if len(raw) < 20 or raw[:4] != b"\x00PSF":
        return {}
    key_table_offset, data_table_offset, num_entries = struct.unpack_from("<III", raw, 8)
    fields: dict[str, Any] = {}
    for i in range(num_entries):
        entry_off = 20 + i * 16
        if entry_off + 16 > len(raw):
            break
        key_off, data_fmt, data_len, _max_len, data_off = struct.unpack_from("<HHIII", raw, entry_off)
        k_start = key_table_offset + key_off
        k_end = raw.find(b"\x00", k_start)
        if k_end == -1:
            continue
        key = raw[k_start:k_end].decode("utf-8", errors="ignore")
        d_start = data_table_offset + data_off
        d_slice = raw[d_start : d_start + data_len]
        if data_fmt in (0x0204, 0x0004):
            fields[key] = d_slice.rstrip(b"\x00").decode("utf-8", errors="ignore").strip()
        elif data_fmt == 0x0404 and len(d_slice) >= 4:
            fields[key] = struct.unpack_from("<I", d_slice, 0)[0]

    title_id = str(fields.get("TITLE_ID") or "").strip().upper()
    content_id = str(fields.get("CONTENT_ID") or "").strip()
    title_name = str(fields.get("TITLE") or "").strip()
    version = str(fields.get("APP_VER") or fields.get("VERSION") or "").strip()
    sys_ver = fields.get("SYSTEM_VER")
    req_fw = f"0x{sys_ver:08x}" if isinstance(sys_ver, int) else ""
    return {
        "platform": "PS5" if title_id.startswith("PPSA") else "PS4",
        "title_id": title_id,
        "content_id": content_id,
        "title_name": title_name,
        "version": version,
        "required_fw": req_fw,
    }


def _extract_embedded_param_json(buf: bytes) -> dict[str, Any]:
    """从 PS5 PKG 缓冲中提取内嵌明文 param.json（常见于 0x80000~0x100000 区间）。"""
    for needle in (b'"titleId"', b'"contentId"'):
        idx = buf.find(needle)
        if idx == -1:
            continue
        start = buf.rfind(b"{", max(0, idx - 2048), idx)
        if start == -1:
            continue
        depth = 0
        end = -1
        limit = min(len(buf), start + 4096)
        for i in range(start, limit):
            b = buf[i]
            if b == 0x7B:  # '{'
                depth += 1
            elif b == 0x7D:  # '}'
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end > start:
            try:
                obj = json.loads(buf[start:end].decode("utf-8", errors="ignore"))
                if isinstance(obj, dict) and (obj.get("titleId") or obj.get("contentId")):
                    return obj
            except Exception:
                pass
    return {}


def parse_pkg_header(pkg_path: Path) -> dict[str, str]:
    meta: dict[str, str] = {
        "platform": "PS4",
        "title_id": "",
        "content_id": "",
        "title_name": pkg_path.stem,
        "version": "",
        "required_fw": "",
    }
    try:
        file_size = pkg_path.stat().st_size
        with pkg_path.open("rb") as f:
            hdr = f.read(0x400)
            if len(hdr) >= 4 and hdr[:4] in (b"\x7fFIH", b"\x7fLIH"):
                # PS5 原生/FPKG（\x7fFIH 本体/DLC，\x7fLIH 增量补丁）
                # 内嵌 \x7fCNT 与 param.json 通常位于 0x80000 ~ 0x100000，扫描前 2MB（必要时补扫尾 1MB）
                meta["platform"] = "PS5"
                f.seek(0)
                head_buf = f.read(min(file_size, 2 * 1024 * 1024))
                buffers = [head_buf]
                if file_size > 2 * 1024 * 1024:
                    tail_len = min(file_size - 2 * 1024 * 1024, 1 * 1024 * 1024)
                    f.seek(file_size - tail_len)
                    buffers.append(f.read(tail_len))

                for buf in buffers:
                    pjson = _extract_embedded_param_json(buf)
                    if pjson:
                        if pjson.get("titleId") and not meta["title_id"]:
                            meta["title_id"] = str(pjson["titleId"]).strip().upper()
                        if pjson.get("contentId") and not meta["content_id"]:
                            meta["content_id"] = str(pjson["contentId"]).strip().upper()
                        if pjson.get("contentVersion") and not meta["version"]:
                            meta["version"] = str(pjson["contentVersion"]).strip()
                        if pjson.get("requiredSystemSoftwareVersion") and not meta["required_fw"]:
                            meta["required_fw"] = str(pjson["requiredSystemSoftwareVersion"]).strip()

                    cnt_off = buf.find(b"\x7fCNT")
                    if cnt_off != -1 and cnt_off + 0x64 <= len(buf) and not meta["content_id"]:
                        cid = buf[cnt_off + 0x40 : cnt_off + 0x64].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                        if cid and CONTENT_ID_RE.search(cid):
                            meta["content_id"] = cid.upper()

                    if meta["content_id"] and not meta["title_id"]:
                        m_tid = TITLE_ID_RE.search(meta["content_id"])
                        if m_tid:
                            meta["title_id"] = m_tid.group(1).upper()

                    if meta["title_id"] and meta["content_id"]:
                        break

                if not meta["content_id"] or not meta["title_id"]:
                    ascii_head = head_buf.decode("latin1", errors="ignore")
                    if not meta["content_id"]:
                        m_cid = CONTENT_ID_RE.search(ascii_head)
                        if m_cid:
                            meta["content_id"] = m_cid.group(1).upper()
                    if not meta["title_id"]:
                        m_tid = TITLE_ID_RE.search(meta["content_id"] or ascii_head)
                        if m_tid:
                            meta["title_id"] = m_tid.group(1).upper()
            elif len(hdr) >= 0x64 and hdr[:4] == b"\x7fCNT":
                cid = hdr[0x40:0x64].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                meta["content_id"] = cid.upper()
                m = TITLE_ID_RE.search(cid)
                if m:
                    meta["title_id"] = m.group(1).upper()
                elif "-" in cid:
                    parts = cid.split("-")
                    if len(parts) >= 2:
                        meta["title_id"] = parts[1].split("_")[0].upper()
    except OSError:
        pass

    if not meta["content_id"]:
        m_cid = CONTENT_ID_RE.search(pkg_path.name)
        if m_cid:
            meta["content_id"] = m_cid.group(1).upper()
    if not meta["title_id"]:
        m = TITLE_ID_RE.search(pkg_path.name)
        if not m and pkg_path.parent.name.lower() != "pkg":
            m = TITLE_ID_RE.search(pkg_path.parent.name)
        if m:
            meta["title_id"] = m.group(1).upper()
    if meta["title_id"].startswith("PPSA") or "PS5" in pkg_path.name.upper():
        meta["platform"] = "PS5"
    return meta


def cache_icon(src_icon: Path, item_id: str, icons_dir: Path) -> str:
    if not src_icon.is_file():
        return ""
    dst_name = f"{item_id}.png"
    dst = icons_dir / dst_name
    try:
        if not dst.exists() or dst.stat().st_mtime < src_icon.stat().st_mtime:
            shutil.copy2(src_icon, dst)
        return dst_name
    except OSError:
        return ""


def inspect_game_folder(folder: Path, data_root: Path, icons_dir: Path) -> dict[str, Any]:
    rel_path = folder.relative_to(data_root).as_posix()
    item_id = make_item_id(rel_path)
    sce_sys = folder / "sce_sys"

    meta: dict[str, str] = {
        "platform": "PS5",
        "title_id": "",
        "content_id": "",
        "title_name": folder.name,
        "version": "",
        "required_fw": "",
    }
    param_json = sce_sys / "param.json"
    param_sfo = sce_sys / "param.sfo"
    try:
        if param_json.is_file():
            meta.update({k: v for k, v in parse_param_json(param_json).items() if v})
        elif param_sfo.is_file():
            meta.update({k: v for k, v in parse_param_sfo(param_sfo).items() if v})
    except Exception:
        pass

    if not meta["title_id"]:
        m = TITLE_ID_RE.search(folder.name)
        if m:
            meta["title_id"] = m.group(1).upper()
    if not meta["title_name"]:
        meta["title_name"] = folder.name

    icon_file = ""
    for cand in (sce_sys / "icon0.png", folder / "icon0.png"):
        if cand.is_file():
            icon_file = cache_icon(cand, item_id, icons_dir)
            break

    return {
        "id": item_id,
        "rel_path": rel_path,
        "item_type": "folder",
        "platform": meta["platform"],
        "title_id": meta["title_id"],
        "content_id": meta["content_id"],
        "title_name": meta["title_name"],
        "version": meta["version"],
        "required_fw": meta["required_fw"],
        "size_bytes": dir_size_bytes(folder),
        "icon_file": icon_file,
        "status": "ready",
        "mtime": folder.stat().st_mtime,
    }


def scan_vault_directory(data_root: Path, icons_dir: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    pkg_dir = data_root / "pkg"
    games_dir = data_root / "games"

    if pkg_dir.is_dir():
        for fp in sorted(pkg_dir.rglob("*.pkg")):
            if not fp.is_file() or fp.name.startswith("."):
                continue
            rel_path = fp.relative_to(data_root).as_posix()
            item_id = make_item_id(rel_path)
            meta = parse_pkg_header(fp)
            items.append(
                {
                    "id": item_id,
                    "rel_path": rel_path,
                    "item_type": "pkg",
                    "platform": meta["platform"],
                    "title_id": meta["title_id"],
                    "content_id": meta["content_id"],
                    "title_name": meta["title_name"],
                    "version": meta["version"],
                    "required_fw": meta["required_fw"],
                    "size_bytes": fp.stat().st_size,
                    "icon_file": "",
                    "status": "ready",
                    "mtime": fp.stat().st_mtime,
                }
            )

    if games_dir.is_dir():
        for entry in sorted(games_dir.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                # 仅索引包含 sce_sys 或 eboot.bin 的有效游戏目录，也兼容普通一级目录
                items.append(inspect_game_folder(entry, data_root, icons_dir))
            elif entry.is_file() and entry.suffix.lower() in IMAGE_EXTENSIONS:
                rel_path = entry.relative_to(data_root).as_posix()
                item_id = make_item_id(rel_path)
                m = TITLE_ID_RE.search(entry.name)
                title_id = m.group(1).upper() if m else ""
                items.append(
                    {
                        "id": item_id,
                        "rel_path": rel_path,
                        "item_type": "image",
                        "platform": "PS5" if (not title_id or title_id.startswith("PPSA")) else "PS4",
                        "title_id": title_id,
                        "content_id": "",
                        "title_name": entry.stem,
                        "version": "",
                        "required_fw": "",
                        "size_bytes": entry.stat().st_size,
                        "icon_file": "",
                        "status": "ready",
                        "mtime": entry.stat().st_mtime,
                    }
                )

    return items
