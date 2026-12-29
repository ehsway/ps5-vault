from __future__ import annotations

import hashlib
import json
import logging
import re
import struct
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import httpx

from .baidu_pan import LS_LINE_RE, BaiduPanManager, format_human_bytes, parse_human_bytes
from .config import Settings
from .db import VaultDB
from .metadata import IMAGE_EXTENSIONS, TITLE_ID_RE
from .pkg_enricher import _lookup_title_id_authoritative

logger = logging.getLogger("ps5_vault.inspector")

INSPECT_CACHE_VERSION = "v3"

PART_RAR_RE = re.compile(r"^(?P<base>.+?)\.part(?P<num>\d+)\.rar$", re.IGNORECASE)
PART_NUM_RE = re.compile(r"^(?P<base>.+?\.(?:7z|zip|rar))\.(?P<num>\d{3})$", re.IGNORECASE)
ARCHIVE_EXTS = (".rar", ".zip", ".7z")
NOISE_DIR_RE = re.compile(
    r"(pc电脑版|pc移植版|windows[-_ ]?x64|防失联|更新群|三群|二群|一群|加群|二维码|qrcode|尽快保存|"
    r"n卡启动器|a卡启动器|inter显卡启动器|显卡启动器|vodka启动器|larp启动器)",
    re.IGNORECASE,
)
NOISE_FILE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".docx", ".doc", ".pdf", ".txt", ".url", ".html", ".mp4", ".mkv", ".avi", ".exe", ".dll", ".bat", ".cmd", ".msi"}
PLUGIN_EXTS = {".elf", ".xml", ".prx", ".plugin", ".ini", ".bin", ".pack"}
DLC_NAME_RE = re.compile(
    r"(?:^|[_\-\s\[\(\.])(?:dlc|unlocker|preorder|contentpack|extra\d*|promo|gtaplus|savedata|story\d*|ultimatepack|bonus|costume|addon|seasonpass)(?:$|[_\-\s\]\)\.\d])",
    re.IGNORECASE,
)
CONTENT_ID_RE = re.compile(r"(?:EP|UP|HP|JP)\d{4}-(?:PPSA|CUSA)\d{5}_\d{2}-[A-Za-z0-9]+", re.IGNORECASE)
BACKPORT_RE = re.compile(r"(?:backport|降级补丁|降级文件|fw[\s_\-]?[456789]\.?x|4\.x|5\.x|9\.x|ps5_pro_9xx)", re.IGNORECASE)
OLD_FW_RE = re.compile(r"(?:仅\s*1[0123]\.?x|13\.60|12\.2\s*[-~]\s*13\.6|etahen[-_ ]?1[0123]\.|y2jb)", re.IGNORECASE)


# ==================== 16KB 远程二进制头透视器 ====================

def _read_vint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n and shift < 70:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            break
        shift += 7
    return val, pos


def parse_rar5_header(data: bytes) -> dict[str, Any]:
    res: dict[str, Any] = {
        "format": "RAR5",
        "encrypted": False,
        "encrypted_headers": False,
        "entries": [],
    }
    pos = 8
    n = len(data)
    seen: list[str] = []
    for _ in range(40):
        if pos + 6 > n:
            break
        pos += 4  # CRC32
        hdr_size, pos = _read_vint(data, pos)
        if hdr_size <= 0 or pos >= n:
            break
        hdr_start = pos
        hdr_end = hdr_start + hdr_size
        hdr_type, p = _read_vint(data, pos)
        hdr_flags, p = _read_vint(data, p)
        extra_size = 0
        data_size = 0
        if hdr_flags & 0x0001:
            extra_size, p = _read_vint(data, p)
        if hdr_flags & 0x0002:
            data_size, p = _read_vint(data, p)

        if hdr_type == 4:
            res["encrypted"] = True
            res["encrypted_headers"] = True
            break

        if hdr_type == 2 and hdr_end <= n:
            try:
                file_flags, p = _read_vint(data, p)
                _unpacked_sz, p = _read_vint(data, p)
                _attrs, p = _read_vint(data, p)
                if file_flags & 0x0002:
                    p += 4
                if file_flags & 0x0004:
                    p += 4
                _comp_info, p = _read_vint(data, p)
                _host_os, p = _read_vint(data, p)
                name_len, p = _read_vint(data, p)
                if 0 < name_len < 512 and p + name_len <= hdr_end:
                    name = data[p : p + name_len].decode("utf-8", errors="replace").strip()
                    p += name_len
                    is_dir = bool(file_flags & 0x0001)
                    if name and not is_dir and name not in seen:
                        seen.append(name)
                # 解析 Extra Area 检查是否含加密记录 (type 0x01)
                if extra_size > 0 and p < hdr_end:
                    ep = hdr_end - extra_size
                    if ep >= p:
                        while ep < hdr_end:
                            rec_sz, ep = _read_vint(data, ep)
                            if rec_sz <= 0 or ep + rec_sz > hdr_end:
                                break
                            rec_end = ep + rec_sz
                            rec_type, _ = _read_vint(data, ep)
                            if rec_type == 0x01:
                                res["encrypted"] = True
                            ep = rec_end
            except Exception:
                pass

        if hdr_end > n or data_size > n:
            break
        pos = hdr_end + data_size
        if len(seen) >= 20:
            break

    if not seen and not res["encrypted_headers"]:
        for m in re.findall(
            rb"[A-Za-z0-9_\-\.\[\]\(\) /]{3,140}\.(?:pkg|bin|elf|exe|json|sfo|rar|zip|7z|prx|xml|ffpkg|img)",
            data,
            re.IGNORECASE,
        ):
            s = m.decode("utf-8", errors="ignore").strip()
            if s and s not in seen:
                seen.append(s)
            if len(seen) >= 15:
                break

    res["entries"] = seen[:20]
    return res


def parse_rar4_header(data: bytes) -> dict[str, Any]:
    res: dict[str, Any] = {
        "format": "RAR4",
        "encrypted": False,
        "encrypted_headers": False,
        "entries": [],
    }
    pos = 7
    n = len(data)
    seen: list[str] = []
    for _ in range(30):
        if pos + 7 > n:
            break
        _crc, htype, hflags, hsize = struct.unpack_from("<HBHH", data, pos)
        if hsize < 7:
            break
        if htype == 0x73 and (hflags & 0x0080):
            res["encrypted"] = True
            res["encrypted_headers"] = True
            break
        pack_size = 0
        if htype == 0x74 and pos + 32 <= n:
            if hflags & 0x0004:
                res["encrypted"] = True
            pack_size, _unp_size, _os, _fcrc, _ftime, _uver, _method, name_size, _attr = struct.unpack_from(
                "<IIBI IBBHI".replace(" ", ""), data, pos + 7
            )
            np = pos + 32
            if hflags & 0x0100:
                np += 8
            if 0 < name_size < 512 and np + name_size <= min(n, pos + hsize):
                name = data[np : np + name_size].decode("utf-8", errors="replace").strip()
                if name and not name.endswith("/") and name not in seen:
                    seen.append(name)
        step = hsize + (pack_size if htype == 0x74 else 0)
        if step <= 0 or pos + step > n:
            break
        pos += step
    res["entries"] = seen[:20]
    return res


def parse_zip_headers(head: bytes, tail: bytes) -> dict[str, Any]:
    res: dict[str, Any] = {
        "format": "ZIP",
        "encrypted": False,
        "encrypted_headers": False,
        "entries": [],
    }
    seen: list[str] = []
    # 1) 优先从尾部 Central Directory 解析完整目录
    buf = tail or head
    idx = 0
    while len(seen) < 25:
        pos = buf.find(b"PK\x01\x02", idx)
        if pos == -1 or pos + 46 > len(buf):
            break
        flags, = struct.unpack_from("<H", buf, pos + 8)
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", buf, pos + 28)
        if flags & 0x0001:
            res["encrypted"] = True
        if 0 < name_len < 512 and pos + 46 + name_len <= len(buf):
            raw_name = buf[pos + 46 : pos + 46 + name_len]
            enc = "utf-8" if (flags & 0x0800) else "gb18030"
            name = raw_name.decode(enc, errors="replace").strip()
            if name and not name.endswith("/") and name not in seen:
                seen.append(name)
        idx = pos + 46 + name_len + extra_len + comment_len

    # 2) 兜底扫 Local File Header
    if not seen and head:
        idx = 0
        while len(seen) < 20:
            pos = head.find(b"PK\x03\x04", idx)
            if pos == -1 or pos + 30 > len(head):
                break
            flags, = struct.unpack_from("<H", head, pos + 6)
            name_len, extra_len = struct.unpack_from("<HH", head, pos + 26)
            if flags & 0x0001:
                res["encrypted"] = True
            if 0 < name_len < 512 and pos + 30 + name_len <= len(head):
                raw_name = head[pos + 30 : pos + 30 + name_len]
                enc = "utf-8" if (flags & 0x0800) else "gb18030"
                name = raw_name.decode(enc, errors="replace").strip()
                if name and not name.endswith("/") and name not in seen:
                    seen.append(name)
            idx = pos + 30 + name_len + extra_len

    res["entries"] = seen[:20]
    return res


def parse_7z_header(head: bytes, tail: bytes) -> dict[str, Any]:
    res: dict[str, Any] = {
        "format": "7Z",
        "encrypted": False,
        "encrypted_headers": False,
        "entries": [],
    }
    seen: list[str] = []
    # 7z 文件名在未压缩/未加密头中为 UTF-16LE；若尾部含 0x17 且无明文扩展名则可能是压缩或加密头
    for buf in (tail, head):
        if not buf:
            continue
        for m in re.findall(
            rb"(?:[A-Za-z0-9_\-\.\[\]\(\) /]\x00){3,120}\.\x00(?:p\x00k\x00g\x00|b\x00i\x00n\x00|e\x00l\x00f\x00|e\x00x\x00e\x00|j\x00s\x00o\x00n\x00|s\x00f\x00o\x00)",
            buf,
            re.IGNORECASE,
        ):
            s = m.decode("utf-16le", errors="ignore").strip()
            if s and s not in seen:
                seen.append(s)
            if len(seen) >= 20:
                break
    if not seen and tail and b"\x06\xf1\x07\x01" in tail:
        # 7z AES-256-SHA256 加密编解码器标识 06 F1 07 01
        res["encrypted"] = True
        res["encrypted_headers"] = True
    res["entries"] = seen[:20]
    return res


def probe_remote_file_header(
    baidu_pan: BaiduPanManager,
    remote_path: str,
    size_bytes: int,
) -> dict[str, Any]:
    """仅读取前 16KB（ZIP/7Z 顺带读尾 64KB），零落盘验证魔数、内部文件名与是否加密。"""
    url, ua = baidu_pan.locate_file(remote_path)
    if not url:
        return {"ok": False, "error": "未获取到直链"}

    ext = Path(remote_path).suffix.lower()
    head_len = 2048 if ext == ".pkg" else 16384
    headers_base = {"User-Agent": ua}

    try:
        with httpx.Client(trust_env=False, timeout=12.0, follow_redirects=True) as client:
            r = client.get(url, headers={**headers_base, "Range": f"bytes=0-{head_len - 1}"})
            if r.status_code not in (200, 206):
                return {"ok": False, "error": f"HTTP {r.status_code}"}
            head = r.content

            if head.startswith(b"\x7fFIH"):
                ascii_h = head[:0x400].decode("latin1", errors="ignore")
                m_tid = TITLE_ID_RE.search(ascii_h)
                return {
                    "ok": True,
                    "format": "PS5_FPKG",
                    "valid_pkg": True,
                    "platform": "PS5",
                    "title_id": m_tid.group(1).upper() if m_tid else "",
                    "encrypted": False,
                    "entries": [],
                }

            if head.startswith(b"\x7fLIH"):
                # PS5 增量升级补丁 FPKG 魔数 (Layered/Delta Image Header)
                ascii_h = head[:0x400].decode("latin1", errors="ignore")
                m_tid = TITLE_ID_RE.search(ascii_h)
                return {
                    "ok": True,
                    "format": "PS5_PATCH_PKG",
                    "valid_pkg": True,
                    "platform": "PS5",
                    "title_id": m_tid.group(1).upper() if m_tid else "",
                    "encrypted": False,
                    "entries": [],
                }

            if head.startswith(b"\x7fCNT"):
                cid = head[0x40:0x64].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip() if len(head) >= 0x64 else ""
                m_tid = TITLE_ID_RE.search(cid)
                return {
                    "ok": True,
                    "format": "PS4_FPKG",
                    "valid_pkg": True,
                    "platform": "PS4",
                    "content_id": cid,
                    "title_id": m_tid.group(1).upper() if m_tid else "",
                    "encrypted": False,
                    "entries": [],
                }

            if head.startswith(b"Rar!\x1a\x07\x01\x00"):
                info = parse_rar5_header(head)
                return {"ok": True, **info}

            if head.startswith(b"Rar!\x1a\x07\x00"):
                info = parse_rar4_header(head)
                return {"ok": True, **info}

            if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
                tail = b""
                if size_bytes > head_len:
                    start_t = max(0, size_bytes - 65536)
                    rt = client.get(url, headers={**headers_base, "Range": f"bytes={start_t}-{size_bytes - 1}"})
                    if rt.status_code in (200, 206):
                        tail = rt.content
                else:
                    tail = head
                info = parse_zip_headers(head, tail)
                return {"ok": True, **info}

            if head.startswith(b"7z\xbc\xaf\x27\x1c"):
                tail = b""
                if size_bytes > head_len:
                    start_t = max(0, size_bytes - 65536)
                    rt = client.get(url, headers={**headers_base, "Range": f"bytes={start_t}-{size_bytes - 1}"})
                    if rt.status_code in (200, 206):
                        tail = rt.content
                else:
                    tail = head
                info = parse_7z_header(head, tail)
                return {"ok": True, **info}

            if head.startswith(b"MZ"):
                return {"ok": True, "format": "WIN_EXE", "valid_pkg": False, "encrypted": False, "entries": []}

            if head.startswith(b"\x7fELF"):
                return {"ok": True, "format": "ELF_PAYLOAD", "valid_pkg": False, "encrypted": False, "entries": []}

            return {
                "ok": True,
                "format": "INVALID_PKG" if ext == ".pkg" else "OTHER",
                "valid_pkg": False,
                "encrypted": False,
                "entries": [],
            }
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:120]}


# ==================== 目录扫描与智能折叠 ====================

def _summarize_noise_subtree(baidu_pan: BaiduPanManager, dir_path: str, max_sub: int = 18) -> tuple[int, int]:
    """对明确非 PS5 噪声目录做轻量体积汇总，避免深挖几百个 PC 零散文件。"""
    total_b = 0
    file_cnt = 0
    pending = [dir_path]
    visited = 0
    t0 = time.time()
    while pending and visited < max_sub and (time.time() - t0) < 8.0:
        cur = pending.pop(0)
        visited += 1
        try:
            rc, out = baidu_pan._run_pcs(["ls", cur], timeout=12.0)
            if rc != 0:
                continue
            for line in out.splitlines():
                m = LS_LINE_RE.match(line)
                if not m:
                    continue
                rn = m.group("name").strip()
                sz = m.group("size").strip()
                if rn.endswith("/") or sz == "-":
                    sn = rn.rstrip("/")
                    if sn:
                        pending.append(f"{cur.rstrip('/')}/{sn}")
                else:
                    total_b += int(parse_human_bytes(sz))
                    file_cnt += 1
        except Exception:
            continue
    return total_b, file_cnt


def _looks_like_dlc_pkg(name: str, size_bytes: int, parent_name: str) -> bool:
    low = name.lower()
    if not low.endswith(".pkg"):
        return False
    if size_bytes >= 200 * 1024 * 1024:
        return False
    if "dlc" in parent_name.lower():
        return True
    if DLC_NAME_RE.search(name):
        return True
    if size_bytes < 50 * 1024 * 1024 and CONTENT_ID_RE.search(name):
        return True
    return False


def scan_and_fold_directory(
    baidu_pan: BaiduPanManager,
    root_path: str,
    max_dirs: int = 50,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """递归扫描网盘目录，并将分卷压缩包、同目录多 DLC、裸游戏目录与非 PS5 噪声子树折叠为清晰逻辑项。"""
    clean_root = "/" + root_path.strip().strip("/")
    logical_items: list[dict[str, Any]] = []
    stats = {"scanned_dirs": 0, "total_raw_files": 0, "truncated": False}

    pending: list[str] = [clean_root]
    t0 = time.time()

    while pending:
        if stats["scanned_dirs"] >= max_dirs or (time.time() - t0) > 25.0:
            stats["truncated"] = True
            break
        cur = pending.pop(0)
        stats["scanned_dirs"] += 1

        try:
            rc, out = baidu_pan._run_pcs(["ls", cur], timeout=15.0)
            if rc != 0:
                continue
        except Exception:
            continue

        subdirs: list[tuple[str, str]] = []
        files: list[dict[str, Any]] = []
        for line in out.splitlines():
            m = LS_LINE_RE.match(line)
            if not m:
                continue
            rn = m.group("name").strip()
            sz_s = m.group("size").strip()
            if rn.endswith("/") or sz_s == "-":
                sn = rn.rstrip("/")
                if sn:
                    subdirs.append((sn, f"{cur.rstrip('/')}/{sn}"))
            else:
                sz_b = int(parse_human_bytes(sz_s))
                files.append(
                    {
                        "name": rn,
                        "path": f"{cur.rstrip('/')}/{rn}",
                        "size_bytes": sz_b,
                        "size_text": sz_s,
                    }
                )
        stats["total_raw_files"] += len(files)

        # 0) 检测是否为裸游戏目录（含 sce_sys 子目录）
        if any(sn.lower() == "sce_sys" for sn, _ in subdirs):
            rel = cur[len(clean_root) :].lstrip("/") or Path(cur).name
            sub_b, sub_cnt = _summarize_noise_subtree(baidu_pan, cur, max_sub=12)
            logical_items.append(
                {
                    "kind": "game_folder",
                    "label": Path(cur).name,
                    "rel_path": rel,
                    "download_paths": [cur],
                    "size_bytes": sub_b,
                    "size_text": format_human_bytes(sub_b) if sub_b > 0 else "文件夹",
                    "file_count": max(1, sub_cnt),
                    "probe_target": None,
                }
            )
            continue

        # 1) 噪声子树直接折叠，不递归展开里面的 100 个 PC/群广告文件
        for sn, sp in subdirs:
            rel_d = sp[len(clean_root) :].lstrip("/")
            if NOISE_DIR_RE.search(sn):
                nb, nc = _summarize_noise_subtree(baidu_pan, sp)
                logical_items.append(
                    {
                        "kind": "noise_dir",
                        "label": sn,
                        "rel_path": rel_d,
                        "download_paths": [sp],
                        "size_bytes": nb,
                        "size_text": format_human_bytes(nb) if nb > 0 else "空文件夹",
                        "file_count": nc,
                        "probe_target": None,
                    }
                )
            else:
                pending.append(sp)

        if not files:
            continue

        used_paths: set[str] = set()
        parent_name = Path(cur).name
        rel_cur = cur[len(clean_root) :].lstrip("/")

        # 2) 同目录多 DLC .pkg 自动合并为一个「DLC 合集」逻辑项（满足用户要求）
        dlc_pkgs = [f for f in files if _looks_like_dlc_pkg(f["name"], f["size_bytes"], parent_name)]
        if len(dlc_pkgs) >= 2:
            dlc_total = sum(f["size_bytes"] for f in dlc_pkgs)
            # 若该目录全都是 DLC pkg（且无子目录），直接下载目录；否则下载精准列表
            use_dir_path = (len(dlc_pkgs) == len(files) and not subdirs and cur != clean_root)
            dl_paths = [cur] if use_dir_path else [f["path"] for f in dlc_pkgs]
            for f in dlc_pkgs:
                used_paths.add(f["path"])
            logical_items.append(
                {
                    "kind": "dlc_bundle",
                    "label": f"{parent_name}（合并 {len(dlc_pkgs)} 个 DLC）",
                    "rel_path": rel_cur or parent_name,
                    "download_paths": dl_paths,
                    "size_bytes": dlc_total,
                    "size_text": format_human_bytes(dlc_total),
                    "file_count": len(dlc_pkgs),
                    "sample_names": [f["name"] for f in dlc_pkgs[:6]],
                    "probe_target": {"path": dlc_pkgs[0]["path"], "size_bytes": dlc_pkgs[0]["size_bytes"]},
                }
            )

        # 3) 分卷压缩包折叠 + 缺卷校验
        vol_groups: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for f in files:
            if f["path"] in used_paths:
                continue
            m = PART_RAR_RE.match(f["name"]) or PART_NUM_RE.match(f["name"])
            if m:
                base_k = m.group("base").strip()
                num = int(m.group("num"))
                vol_groups.setdefault(base_k, []).append((num, f))

        for base_k, pairs in vol_groups.items():
            pairs.sort(key=lambda x: x[0])
            nums = [p[0] for p in pairs]
            max_num = max(nums)
            expected = set(range(1, max_num + 1))
            missing = sorted(expected - set(nums))
            # 单卷或多卷均可处理（单卷但命名为 part01 可能是缺后续卷）
            vol_files = [p[1] for p in pairs]
            for f in vol_files:
                used_paths.add(f["path"])
            tot_b = sum(f["size_bytes"] for f in vol_files)
            use_dir_path = (len(vol_files) == len(files) and not subdirs)
            dl_paths = [cur] if use_dir_path else [f["path"] for f in vol_files]
            first_f = vol_files[0]
            rel_label = f"{rel_cur}/{base_k}" if rel_cur else base_k
            logical_items.append(
                {
                    "kind": "archive_multi",
                    "label": f"{base_k}（共 {len(vol_files)} 卷）",
                    "rel_path": rel_label,
                    "download_paths": dl_paths,
                    "size_bytes": tot_b,
                    "size_text": format_human_bytes(tot_b),
                    "file_count": len(vol_files),
                    "volume_count": len(vol_files),
                    "volume_complete": len(missing) == 0 and nums[0] == 1,
                    "missing_volumes": missing[:10],
                    "probe_target": {"path": first_f["path"], "size_bytes": first_f["size_bytes"]},
                }
            )

        # 4) 剩余单个文件
        for f in files:
            if f["path"] in used_paths:
                continue
            fn = f["name"]
            ext = Path(fn).suffix.lower()
            rel_f = f"{rel_cur}/{fn}" if rel_cur else fn
            if ext == ".pkg":
                kind = "pkg"
                probe_t = {"path": f["path"], "size_bytes": f["size_bytes"]}
            elif ext in ARCHIVE_EXTS:
                kind = "archive_single"
                probe_t = {"path": f["path"], "size_bytes": f["size_bytes"]}
            elif ext in IMAGE_EXTENSIONS:
                kind = "image"
                probe_t = None
            elif ext in PLUGIN_EXTS:
                kind = "plugin_file"
                probe_t = None
            elif ext in NOISE_FILE_EXTS:
                kind = "noise_file"
                # 若伪装成大 .mp4 (>100MB)，依然允许 2KB 探测魔数防改后缀躲和谐
                probe_t = {"path": f["path"], "size_bytes": f["size_bytes"]} if f["size_bytes"] >= 100 * 1024 * 1024 else None
            else:
                kind = "other_file"
                probe_t = {"path": f["path"], "size_bytes": f["size_bytes"]} if f["size_bytes"] >= 50 * 1024 * 1024 else None

            logical_items.append(
                {
                    "kind": kind,
                    "label": fn,
                    "rel_path": rel_f,
                    "download_paths": [f["path"]],
                    "size_bytes": f["size_bytes"],
                    "size_text": f["size_text"],
                    "file_count": 1,
                    "probe_target": probe_t,
                }
            )

    # 给每一项分配稳定短 ID，按重要性与体积排序
    kind_prio = {
        "pkg": 0,
        "archive_multi": 1,
        "game_folder": 2,
        "dlc_bundle": 3,
        "archive_single": 4,
        "image": 5,
        "plugin_file": 6,
        "other_file": 7,
        "noise_file": 8,
        "noise_dir": 9,
    }
    logical_items.sort(key=lambda x: (kind_prio.get(x["kind"], 9), -int(x["size_bytes"] or 0), x["rel_path"]))
    for idx, it in enumerate(logical_items, 1):
        it["id"] = f"item_{idx}"

    return logical_items, stats


# ==================== Title ID 反查 + DeepSeek 整包裁决 ====================

def _resolve_title_ids(
    root_path: str,
    items: list[dict[str, Any]],
    db: VaultDB,
    settings: Settings,
) -> dict[str, str]:
    found: set[str] = set()
    for m in TITLE_ID_RE.findall(root_path):
        found.add(m.upper())
    for it in items:
        for m in TITLE_ID_RE.findall(f"{it.get('rel_path', '')} {it.get('label', '')}"):
            found.add(m.upper())
        for sn in it.get("sample_names") or []:
            for m in TITLE_ID_RE.findall(sn):
                found.add(m.upper())
        pr = it.get("probe") or {}
        if pr.get("title_id"):
            found.add(str(pr["title_id"]).upper())
        for en in pr.get("entries") or []:
            for m in TITLE_ID_RE.findall(en):
                found.add(m.upper())

    if not found:
        return {}

    catalog = db.list_catalog_games()
    cat_by_tid: dict[str, str] = {}
    for g in catalog:
        for t in g.get("title_ids") or []:
            cat_by_tid[str(t).upper()] = f"{g['title']} ({g.get('subtitle') or ''})".strip()

    resolved: dict[str, str] = {}
    for tid in sorted(found)[:6]:
        if tid in cat_by_tid:
            resolved[tid] = cat_by_tid[tid]
            continue
        ck = f"tid_official:{tid}"
        cached = db.get_cache(ck)
        if cached and isinstance(cached[0], str) and cached[0]:
            resolved[tid] = cached[0]
            continue
        raw_name = _lookup_title_id_authoritative(tid, settings)
        if raw_name:
            db.set_cache(ck, raw_name)
            resolved[tid] = raw_name
    return resolved


def _fw_major(fw: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)", fw or "")
    try:
        return float(m.group(1)) if m else 14.4
    except ValueError:
        return 14.4


def _rule_fallback_judge(
    root_path: str,
    items: list[dict[str, Any]],
    tid_map: dict[str, str],
    ps5_firmware: str = "14.40",
) -> dict[str, Any]:
    """当 LLM 不可用或返回异常时的确定性规则裁决兜底。"""
    fw = (ps5_firmware or "14.40").strip()
    high_fw = _fw_major(fw) >= 10.0
    judged_items: list[dict[str, Any]] = []
    rec_ids: list[str] = []
    for it in items:
        rel = it["rel_path"]
        kind = it["kind"]
        pr = it.get("probe") or {}
        entries_txt = " ".join(pr.get("entries") or []).lower()
        cat = "unusable"
        role = "noise"
        reason = "非 PS5 游戏文件"

        if kind in ("noise_dir", "noise_file"):
            if pr.get("valid_pkg"):
                cat, role, reason = "installable", "base", f"实测为伪装后缀的真 {pr.get('platform', 'PS5')} PKG"
            else:
                cat, role, reason = "unusable", "pc_or_emu" if "pc" in rel.lower() else "noise", "非 PS5 资源/广告杂项"
        elif kind == "archive_multi" and not it.get("volume_complete", True):
            cat, role, reason = "unusable", "broken", f"分卷缺失：{it.get('missing_volumes')}"
        elif pr.get("encrypted"):
            cat, role, reason = "caution", "encrypted", "压缩包带解压密码，请先确认密码"
        elif high_fw and BACKPORT_RE.search(rel):
            cat, role, reason = "incompatible", "backport", f"低固件降级补丁，{fw} 无需下载"
        elif high_fw and OLD_FW_RE.search(rel):
            cat, role, reason = "incompatible", "wrong_fw", f"仅适用于旧版固件（12.x/13.x），{fw} 不适用"
        elif "windows" in rel.lower() or "win64" in rel.lower() or ".exe" in entries_txt or pr.get("format") == "WIN_EXE":
            cat, role, reason = "unusable", "pc_or_emu", "Windows PC 版或模拟器，PS5 不可用"
        elif kind == "plugin_file" or pr.get("format") == "ELF_PAYLOAD":
            cat, role, reason = "plugin", "plugin", "PS5 外挂插件/帧率补丁（非游戏安装包）"
        elif kind == "dlc_bundle":
            cat, role, reason = "installable", "dlc_bundle", f"同目录 {it['file_count']} 个 DLC 合集（已合并）"
        elif kind == "game_folder":
            cat, role, reason = "installable", "game_folder", "裸游戏目录（含 sce_sys），可直接安装"
        elif kind == "pkg":
            if pr.get("format") == "INVALID_PKG":
                cat, role, reason = "unusable", "broken", "文件头魔数非标准 PS4/PS5 PKG"
            elif "xplorer" in rel.lower():
                cat, role, reason = "plugin", "tool", "PS5 自制文件管理工具（非游戏）"
            elif any(k in rel.lower() for k in ("patch", "补丁", "update")) and it["size_bytes"] < 50 * 1024 * 1024 * 1024:
                cat, role, reason = "installable", "patch", "升级补丁 PKG"
            elif it["size_bytes"] < 50 * 1024 * 1024 and DLC_NAME_RE.search(rel):
                cat, role, reason = "installable", "dlc", "游戏 DLC PKG"
            else:
                cat, role, reason = "installable", "base", f"已校验 {pr.get('platform') or 'PS5'} 游戏本体 PKG"
        elif kind in ("archive_multi", "archive_single"):
            if ".pkg" in entries_txt or "param.json" in entries_txt or "param.sfo" in entries_txt:
                if "dlc" in rel.lower() or "dlc" in entries_txt:
                    cat, role, reason = "installable", "dlc", "压缩包内透视含 DLC .pkg，无密码"
                else:
                    cat, role, reason = "installable", "base", "压缩包内透视含游戏 .pkg，无密码"
            elif any(k in entries_txt for k in (".elf", ".prx", ".xml")):
                cat, role, reason = "plugin", "plugin", "压缩包内为 PS5 插件/补丁文件"
            else:
                cat, role, reason = "caution", "base", "未能透视压缩包内部，请手动核实"

        judged_items.append({"id": it["id"], "category": cat, "role": role, "reason": reason})
        if cat == "installable":
            rec_ids.append(it["id"])

    first_tid = next(iter(tid_map.keys()), "")
    game_title = tid_map.get(first_tid) or Path(root_path).name
    plans = []
    if rec_ids:
        plans.append(
            {
                "id": "plan_a",
                "name": "推荐方案 · 全部可安装游戏文件",
                "recommended": True,
                "description": f"按规则筛选出的 PS5 {fw} 可直接安装项（已排除 PC 版与不兼容包）",
                "item_ids": rec_ids,
                "warnings": [],
            }
        )
    return {
        "game_title": game_title,
        "title_id": first_tid,
        "summary": "已完成目录折叠与 16KB 文件头透视（规则模式）。",
        "items": judged_items,
        "plans": plans,
    }


def _call_deepseek_judge(
    root_path: str,
    items: list[dict[str, Any]],
    tid_map: dict[str, str],
    settings: Settings,
) -> dict[str, Any] | None:
    if not settings.translate_api_key:
        return None

    compact_items = []
    for it in items:
        pr = it.get("probe") or {}
        entry: dict[str, Any] = {
            "id": it["id"],
            "kind": it["kind"],
            "rel_path": it["rel_path"],
            "size": it["size_text"],
            "size_bytes": it["size_bytes"],
            "file_count": it["file_count"],
        }
        if it["kind"] == "archive_multi":
            entry["volume_complete"] = it.get("volume_complete", True)
            if it.get("missing_volumes"):
                entry["missing_volumes"] = it["missing_volumes"]
        if it.get("sample_names"):
            entry["sample_names"] = it["sample_names"]
        if pr.get("ok"):
            probe_brief: dict[str, Any] = {"format": pr.get("format", "")}
            if pr.get("platform"):
                probe_brief["platform"] = pr["platform"]
            if pr.get("title_id"):
                probe_brief["title_id"] = pr["title_id"]
            if pr.get("encrypted"):
                probe_brief["encrypted"] = True
            if pr.get("encrypted_headers"):
                probe_brief["encrypted_headers"] = True
            if pr.get("entries"):
                probe_brief["inside_files"] = pr["entries"][:12]
            entry["probe_16kb"] = probe_brief
        compact_items.append(entry)

    fw = (settings.ps5_firmware or "14.40").strip()
    high_fw = _fw_major(fw) >= 10.0
    fw_rule = (
        f"- 当前固件为高版本 {fw}，绝对不需要 4.xx/5.xx/9.xx 等任何低固件降级补丁 (backport)；也不适用明确标注仅低固件（如 12.x/13.x/13.60）的旧补丁、旧插件（如 etaHEN-13.60）或旧版越狱入口（如 PPSA01650 YouTube Y2JB）。\n\n"
        if high_fw
        else f"- 当前固件为 {fw}，若存在明确匹配 {fw} 的 backport 降级补丁可标为 installable/plugin 并说明用法，其他不匹配固件段的降级包标为 incompatible。\n\n"
    )
    prompt = (
        "你是 PS5 破解资源与固件兼容性专家。请结合「用户主机画像」和「16KB 远程文件头透视证据」，"
        "对百度网盘这个游戏文件夹进行整包体检，并输出严格 JSON。\n\n"
        "【用户主机画像】\n"
        f"- 主机：PS5，当前固件 {fw}（配合 ShadowMountPlus 等自制安装器）\n"
        "- 原生支持：PS5 FPKG (魔数 PS5_FPKG)、PS5 增量补丁 PKG (魔数 PS5_PATCH_PKG)、PS4 FPKG (魔数 PS4_FPKG)、裸游戏目录 (sce_sys)、以及内部含上述文件的无密码压缩包。\n"
        f"{fw_rule}"
        "【分类 category 枚举（五选一）】\n"
        f"1. installable：可直接下载并安装到 PS5 {fw} 的游戏本体、升级补丁、DLC 或 DLC 合集\n"
        "2. plugin：PS5 辅助工具/帧率补丁/修改器（.elf/.xml/.prx/PS5-Xplorer 等），不是游戏安装包\n"
        "3. caution：带解压密码的加密包，或无法确认内部内容的可疑黑盒\n"
        "4. incompatible：与当前固件不匹配的降级补丁(backport)、旧固件专用补丁/工具/越狱App(如PPSA01650 YouTube)\n"
        "5. unusable：PC电脑版、Xbox移植版、Windows模拟器(Kyty/vodka/larp)、群广告、图片文档、缺卷残包、非法魔数文件\n\n"
        "【role 枚举】base / patch / dlc_bundle / dlc / game_folder / plugin / tool / backport / wrong_fw / pc_or_emu / noise / encrypted / broken / duplicate\n\n"
        "【生成下载方案 plans 的核心原则】\n"
        "- 只放 category == 'installable' 的 item_id，绝不把 PC 版、不兼容固件包、插件、缺卷包放进方案！\n"
        "- 同一款游戏如果存在**两套互斥本体**（例如官版+补丁 vs 独立汉化/语音版），必须拆分成「方案 A（recommended: true）」和「方案 B（recommended: false）」，绝不能把两套本体塞进同一个方案！\n"
        "- 如果某个 DLC 目录是另一个更全 DLC 合集的重复子集（如 2DLC 已被 13 DLC 包含），在方案里只选最全的那个，并在重复项 reason 里说明「已被更全 DLC 合集包含」。\n"
        "- 如果只有一套清晰本体（+可选 DLC），只需给出 1 个推荐方案。\n"
        "- game_title 请给出大陆玩家最常用的简体中文游戏名。\n\n"
        f"【目标目录】{root_path}\n"
        f"【查到的 Title ID 对应表】{json.dumps(tid_map, ensure_ascii=False)}\n"
        f"【目录折叠清单与 16KB 透视证据】\n{json.dumps(compact_items, ensure_ascii=False)}\n\n"
        "只输出纯 JSON（不要 markdown 代码块），格式如下：\n"
        "{\n"
        '  "game_title": "简体中文游戏名",\n'
        '  "title_id": "主游戏 Title ID（如 PPSA26344，没有则空字符串）",\n'
        f'  "summary": "2句话以内的清晰中文体检总结，点明是否可直接装到 PS5 {fw} 以及避开了哪些坑",\n'
        '  "items": [{"id": "item_1", "category": "installable", "role": "base", "reason": "简短原因(<=30字)"}],\n'
        '  "plans": [{"id": "plan_a", "name": "方案名称", "recommended": true, "description": "一句话说明包含内容", "item_ids": ["item_1"], "warnings": []}]\n'
        "}"
    )

    try:
        with httpx.Client(trust_env=False, timeout=45.0) as client:
            r = client.post(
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
                return json.loads(text[s : e + 1])
    except Exception as exc:
        logger.warning("DeepSeek directory inspect failed for %s: %s", root_path, exc)
    return None


def _apply_safety_guardrails(
    ai_result: dict[str, Any],
    items: list[dict[str, Any]],
    ps5_firmware: str = "14.40",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """硬护栏后校验：结合 16KB 实锤结果与缺卷校验，修正任何潜在幻觉，并由代码精确汇总下载路径与总大小。"""
    fw = (ps5_firmware or "14.40").strip()
    high_fw = _fw_major(fw) >= 10.0
    by_id = {it["id"]: it for it in items}
    ai_by_id = {
        str(x.get("id")): x
        for x in (ai_result.get("items") or [])
        if isinstance(x, dict) and x.get("id") in by_id
    }

    valid_cats = {"installable", "plugin", "caution", "incompatible", "unusable"}
    merged_items: list[dict[str, Any]] = []

    for it in items:
        iid = it["id"]
        ai_x = ai_by_id.get(iid, {})
        cat = str(ai_x.get("category") or "").strip().lower()
        role = str(ai_x.get("role") or "").strip().lower()
        reason = str(ai_x.get("reason") or "").strip()

        pr = it.get("probe") or {}
        rel = it["rel_path"]

        if cat not in valid_cats:
            # 缺项兜底
            if it["kind"] in ("noise_dir", "noise_file"):
                cat, role = "unusable", "noise"
            elif it["kind"] == "plugin_file":
                cat, role = "plugin", "plugin"
            else:
                cat, role = "caution", "other"

        # 硬护栏 1：明确缺卷必须标 unusable
        if it["kind"] == "archive_multi" and not it.get("volume_complete", True):
            cat = "unusable"
            role = "broken"
            reason = f"分卷不完整，缺失卷号：{it.get('missing_volumes')}"

        # 硬护栏 2：16KB 实锤是非法 PKG 或 Windows EXE
        if pr.get("format") == "WIN_EXE":
            cat, role, reason = "unusable", "pc_or_emu", "16KB 透视实锤为 Windows 可执行文件 (.exe)"
        elif pr.get("format") == "INVALID_PKG":
            cat, role, reason = "unusable", "broken", "16KB 透视魔数非标准 PS4/PS5 PKG"

        # 硬护栏 3：明显噪声目录/文件（除非 16KB 透视实锤为伪装后缀的真 PKG）
        if it["kind"] in ("noise_dir", "noise_file") and not pr.get("valid_pkg"):
            cat = "unusable"
            if not reason:
                reason = "非 PS5 资源或广告杂项"

        # 硬护栏 4：明确加密包绝不静默归入 installable
        if pr.get("encrypted"):
            if pr.get("encrypted_headers"):
                cat, role = "caution", "encrypted"
                reason = "🔒 压缩包已加密（连文件名都加密），需先确认解压密码"
            elif cat == "installable":
                cat, role = "caution", "encrypted"
                reason = f"🔒 压缩包设有解压密码（{reason or '请先确认密码再下'}）"

        # 硬护栏 5：高固件下明确 backport / 仅 13.xx 降级
        if high_fw and BACKPORT_RE.search(rel) and cat == "installable":
            cat, role = "incompatible", "backport"
            reason = f"低固件降级补丁，{fw} 无需下载"
        if high_fw and OLD_FW_RE.search(rel) and cat == "installable":
            cat, role = "incompatible", "wrong_fw"
            reason = f"标注仅适用旧固件（12.x/13.x），{fw} 不适用"

        # 整理给前端展示的透视摘要
        probe_badge = ""
        if pr.get("ok"):
            fmt = pr.get("format", "")
            if fmt == "PS5_FPKG":
                probe_badge = "16KB验真: 真PS5 PKG"
            elif fmt == "PS5_PATCH_PKG":
                probe_badge = "16KB验真: 真PS5 补丁PKG"
            elif fmt == "PS4_FPKG":
                probe_badge = "16KB验真: 真PS4 PKG"
            elif fmt in ("RAR5", "RAR4", "ZIP", "7Z"):
                if pr.get("encrypted"):
                    probe_badge = f"🔒 {fmt} 已加密"
                elif pr.get("entries"):
                    first_e = Path(pr["entries"][0]).name
                    more = f" 等{len(pr['entries'])}项" if len(pr["entries"]) > 1 else ""
                    probe_badge = f"透视({fmt}): {first_e}{more}"
                else:
                    probe_badge = f"透视({fmt}): 无密码"

        merged_items.append(
            {
                "id": iid,
                "kind": it["kind"],
                "label": it["label"],
                "rel_path": rel,
                "download_paths": it["download_paths"],
                "size_bytes": it["size_bytes"],
                "size_text": it["size_text"],
                "file_count": it["file_count"],
                "category": cat,
                "role": role or "other",
                "reason": reason or "已检查",
                "probe_badge": probe_badge,
                "probe_entries": (pr.get("entries") or [])[:10],
                "encrypted": bool(pr.get("encrypted")),
                "volume_complete": it.get("volume_complete", True),
                "missing_volumes": it.get("missing_volumes") or [],
            }
        )

    merged_by_id = {x["id"]: x for x in merged_items}

    # 校验并重算方案的真实 download_paths 与总大小
    best_dlc_items = [
        x for x in merged_items
        if x["category"] == "installable" and x["role"] in ("dlc_bundle", "dlc")
    ]
    best_dlc_items.sort(key=lambda x: (-int(x.get("file_count") or 1), -int(x.get("size_bytes") or 0)))

    clean_plans: list[dict[str, Any]] = []
    for idx, p in enumerate(ai_result.get("plans") or [], 1):
        if not isinstance(p, dict):
            continue
        raw_ids = [str(x) for x in (p.get("item_ids") or []) if str(x) in merged_by_id]
        # 只允许安全可安装项进入方案
        ok_ids = [iid for iid in raw_ids if merged_by_id[iid]["category"] == "installable"]
        if not ok_ids:
            continue
        # 防漏补全：若方案标题/说明提及 DLC 且存在最佳 DLC 合集但模型漏填了其 item_id，自动补齐
        p_text = f"{p.get('name', '')} {p.get('description', '')}".lower()
        has_dlc_in_plan = any(merged_by_id[iid]["role"] in ("dlc_bundle", "dlc") for iid in ok_ids)
        if best_dlc_items and not has_dlc_in_plan and "dlc" in p_text:
            ok_ids.append(best_dlc_items[0]["id"])
        dl_paths: list[str] = []
        tot_b = 0
        tot_files = 0
        labels: list[str] = []
        for iid in ok_ids:
            mit = merged_by_id[iid]
            tot_b += int(mit["size_bytes"] or 0)
            tot_files += int(mit["file_count"] or 1)
            labels.append(mit["label"])
            for dp in mit["download_paths"]:
                if dp not in dl_paths:
                    dl_paths.append(dp)
        clean_plans.append(
            {
                "id": str(p.get("id") or f"plan_{idx}"),
                "name": str(p.get("name") or f"方案 {idx}"),
                "recommended": bool(p.get("recommended", idx == 1)),
                "description": str(p.get("description") or ""),
                "item_ids": ok_ids,
                "item_labels": labels,
                "download_paths": dl_paths,
                "total_bytes": tot_b,
                "total_size_text": format_human_bytes(tot_b),
                "total_files": tot_files,
                "warnings": [str(w) for w in (p.get("warnings") or []) if str(w).strip()],
            }
        )

    # 若方案被护栏清空，但存在可安装项，自动兜底生成一个推荐方案
    if not clean_plans:
        inst_ids = [x["id"] for x in merged_items if x["category"] == "installable"]
        if inst_ids:
            dl_paths = []
            tot_b = 0
            tot_files = 0
            for iid in inst_ids:
                mit = merged_by_id[iid]
                tot_b += int(mit["size_bytes"] or 0)
                tot_files += int(mit["file_count"] or 1)
                for dp in mit["download_paths"]:
                    if dp not in dl_paths:
                        dl_paths.append(dp)
            clean_plans.append(
                {
                    "id": "plan_auto",
                    "name": "推荐方案 · 可安装游戏合集",
                    "recommended": True,
                    "description": "包含该目录下校验通过的全部可安装游戏项",
                    "item_ids": inst_ids,
                    "item_labels": [merged_by_id[iid]["label"] for iid in inst_ids],
                    "download_paths": dl_paths,
                    "total_bytes": tot_b,
                    "total_size_text": format_human_bytes(tot_b),
                    "total_files": tot_files,
                    "warnings": [],
                }
            )

    return merged_items, clean_plans


def inspect_baidu_directory(
    remote_path: str,
    baidu_pan: BaiduPanManager,
    db: VaultDB,
    settings: Settings,
    force: bool = False,
) -> dict[str, Any]:
    """对百度网盘单个目录执行完整四步智能体检，并按目录结构指纹缓存。"""
    acct = baidu_pan.get_account_status()
    if not acct["logged_in"]:
        raise RuntimeError("请先登录百度网盘账号")

    clean_path = "/" + (remote_path or "").strip().strip("/")
    if clean_path == "/":
        raise ValueError("请选择具体游戏文件夹进行体检，不要直接扫描网盘根目录")

    fw = (settings.ps5_firmware or "14.40").strip()
    t_start = time.time()
    items, scan_stats = scan_and_fold_directory(baidu_pan, clean_path)
    if not items:
        return {
            "ok": True,
            "path": clean_path,
            "cached": False,
            "game_title": Path(clean_path).name,
            "title_id": "",
            "summary": "该目录下未发现任何文件。",
            "target_firmware": f"PS5 {fw}",
            "model": settings.translate_model,
            "plans": [],
            "items": [],
            "counts": {"installable": 0, "plugin": 0, "caution": 0, "incompatible": 0, "unusable": 0},
            "excluded_bytes": 0,
            "excluded_size_text": "0B",
            "elapsed_sec": round(time.time() - t_start, 2),
        }

    # 计算目录指纹用于零延迟缓存（纳入目标固件版本）
    sig_src = json.dumps(
        [(it["rel_path"], it["kind"], it["size_bytes"], it["file_count"]) for it in items],
        ensure_ascii=False,
    )
    fp_hash = hashlib.sha1(f"{INSPECT_CACHE_VERSION}|{fw}|{clean_path}|{sig_src}".encode("utf-8")).hexdigest()[:20]
    cache_key = f"baidu_inspect:{clean_path}"
    if not force:
        cached = db.get_cache(cache_key)
        if cached and isinstance(cached[0], dict) and cached[0].get("fingerprint") == fp_hash:
            return {**cached[0], "cached": True}

    # 第 2 步：对代表文件做 16KB 并发 Range 透视（最多 10 个，3 并发防风控）
    probe_candidates = [it for it in items if it.get("probe_target")][:10]
    if probe_candidates:
        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_map = {
                pool.submit(
                    probe_remote_file_header,
                    baidu_pan,
                    it["probe_target"]["path"],
                    int(it["probe_target"]["size_bytes"] or 0),
                ): it
                for it in probe_candidates
            }
            for fut in as_completed(fut_map):
                it = fut_map[fut]
                try:
                    it["probe"] = fut.result()
                except Exception as exc:
                    it["probe"] = {"ok": False, "error": str(exc)[:100]}

    # 第 3 步：Title ID 权威反查 + DeepSeek 整包裁决
    tid_map = _resolve_title_ids(clean_path, items, db, settings)
    ai_res = _call_deepseek_judge(clean_path, items, tid_map, settings)
    used_llm = ai_res is not None
    if ai_res is None:
        ai_res = _rule_fallback_judge(clean_path, items, tid_map, ps5_firmware=fw)

    merged_items, clean_plans = _apply_safety_guardrails(ai_res, items, ps5_firmware=fw)

    counts = {"installable": 0, "plugin": 0, "caution": 0, "incompatible": 0, "unusable": 0}
    excluded_bytes = 0
    for it in merged_items:
        counts[it["category"]] = counts.get(it["category"], 0) + 1
        if it["category"] in ("incompatible", "unusable"):
            excluded_bytes += int(it["size_bytes"] or 0)

    report = {
        "ok": True,
        "path": clean_path,
        "fingerprint": fp_hash,
        "cached": False,
        "used_llm": used_llm,
        "model": settings.translate_model if used_llm else "rules-fallback",
        "target_firmware": f"PS5 {fw}",
        "game_title": str(ai_res.get("game_title") or Path(clean_path).name).strip(),
        "title_id": str(ai_res.get("title_id") or next(iter(tid_map.keys()), "")).strip().upper(),
        "title_id_map": tid_map,
        "summary": str(ai_res.get("summary") or "").strip(),
        "plans": clean_plans,
        "items": merged_items,
        "counts": counts,
        "excluded_bytes": excluded_bytes,
        "excluded_size_text": format_human_bytes(excluded_bytes),
        "probed_count": len(probe_candidates),
        "scan_stats": scan_stats,
        "elapsed_sec": round(time.time() - t_start, 2),
        "inspected_at": time.time(),
    }

    db.set_cache(cache_key, report)
    return report


def get_cached_inspect_briefs(paths: list[str], db: VaultDB) -> dict[str, dict[str, Any]]:
    """批量读取目录列表的已缓存体检摘要，0 延迟在网盘目录行上展示游戏真名与状态徽标。"""
    out: dict[str, dict[str, Any]] = {}
    for p in paths:
        cp = "/" + (p or "").strip().strip("/")
        cached = db.get_cache(f"baidu_inspect:{cp}")
        if not cached or not isinstance(cached[0], dict):
            continue
        rep = cached[0]
        rec_plan = next((pl for pl in (rep.get("plans") or []) if pl.get("recommended")), None) or (
            rep.get("plans")[0] if rep.get("plans") else None
        )
        out[cp] = {
            "game_title": rep.get("game_title", ""),
            "title_id": rep.get("title_id", ""),
            "installable_count": (rep.get("counts") or {}).get("installable", 0),
            "caution_count": (rep.get("counts") or {}).get("caution", 0),
            "excluded_count": (rep.get("counts") or {}).get("incompatible", 0) + (rep.get("counts") or {}).get("unusable", 0),
            "rec_size_text": rec_plan.get("total_size_text", "") if rec_plan else "",
            "plan_count": len(rep.get("plans") or []),
        }
    return out
