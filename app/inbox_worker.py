from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable

from .config import Settings
from .db import VaultDB
from .metadata import IMAGE_EXTENSIONS, parse_param_json, parse_param_sfo

logger = logging.getLogger("ps5_vault.inbox")

ARCHIVE_EXTS = (".zip", ".7z", ".rar", ".tar", ".tar.gz", ".tgz")
PART_RAR_RE = re.compile(r"^(?P<base>.+)\.part(?P<num>\d+)\.rar$", re.IGNORECASE)
PART_NUM_RE = re.compile(r"^(?P<base>.+\.(?:7z|zip|rar))\.(?P<num>\d{3})$", re.IGNORECASE)


def find_7z_binary() -> str | None:
    for cand in ("/usr/local/bin/7zzs", "7zzs", "7zz", "7z", "7za"):
        if cand.startswith("/"):
            if Path(cand).is_file():
                return cand
        else:
            path = shutil.which(cand)
            if path:
                return path
    return None


def safe_folder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" ._")
    return cleaned[:96] or "PS5_Item"


def is_secondary_volume(filename: str) -> bool:
    m = PART_RAR_RE.match(filename)
    if m:
        return int(m.group("num")) > 1
    m2 = PART_NUM_RE.match(filename)
    if m2:
        return int(m2.group("num")) > 1
    return False


def collect_related_volumes(first_file: Path) -> list[Path]:
    name = first_file.name
    parent = first_file.parent
    m = PART_RAR_RE.match(name)
    if m:
        base = m.group("base").lower()
        vols = [
            p
            for p in parent.iterdir()
            if p.is_file()
            and (pm := PART_RAR_RE.match(p.name)) is not None
            and pm.group("base").lower() == base
        ]
        return sorted(vols)
    m2 = PART_NUM_RE.match(name)
    if m2:
        base = m2.group("base").lower()
        vols = [
            p
            for p in parent.iterdir()
            if p.is_file()
            and (pm := PART_NUM_RE.match(p.name)) is not None
            and pm.group("base").lower() == base
        ]
        return sorted(vols)
    return [first_file]


def is_archive_file(path: Path) -> bool:
    low = path.name.lower()
    if low.endswith(ARCHIVE_EXTS):
        return True
    if PART_NUM_RE.match(path.name):
        return True
    return False


def unique_target(dest_dir: Path, name: str) -> Path:
    cand = dest_dir / name
    if not cand.exists():
        return cand
    stem = Path(name).stem
    suffix = Path(name).suffix
    idx = 2
    while True:
        alt = dest_dir / (f"{stem}_{idx}{suffix}" if suffix else f"{name}_{idx}")
        if not alt.exists():
            return alt
        idx += 1


def find_game_roots(extract_root: Path) -> list[Path]:
    """查找包含 sce_sys/param.json 或 sce_sys/param.sfo 的真实游戏根目录，自动剥除多余嵌套层。"""
    roots: list[Path] = []
    for root, dirs, _files in os.walk(extract_root):
        if "sce_sys" in dirs:
            sce = Path(root) / "sce_sys"
            if (sce / "param.json").is_file() or (sce / "param.sfo").is_file():
                roots.append(Path(root))
                dirs.clear()  # 不再往游戏目录内部递归
    return roots


def preferred_game_dirname(game_root: Path, fallback_name: str) -> str:
    sce = game_root / "sce_sys"
    title_id = ""
    title_name = ""
    try:
        if (sce / "param.json").is_file():
            meta = parse_param_json(sce / "param.json")
            title_id = meta.get("title_id", "")
            title_name = meta.get("title_name", "")
        elif (sce / "param.sfo").is_file():
            meta = parse_param_sfo(sce / "param.sfo")
            title_id = meta.get("title_id", "")
            title_name = meta.get("title_name", "")
    except Exception:
        pass
    if title_id and title_name:
        return safe_folder_name(f"{title_id}_{title_name}")
    if title_id:
        return safe_folder_name(title_id)
    if title_name:
        return safe_folder_name(title_name)
    return safe_folder_name(fallback_name)


class InboxWorker:
    def __init__(
        self,
        settings: Settings,
        db: VaultDB,
        on_library_changed: Callable[[], None],
    ) -> None:
        self.settings = settings
        self.db = db
        self.on_library_changed = on_library_changed
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen_fingerprints: dict[str, tuple[int, float, float]] = {}
        self._failed_fingerprints: dict[str, tuple[int, float]] = {}
        self._active_lock = threading.Lock()
        self.current_job: dict[str, str] | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="inbox-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def trigger_scan(self, clear_failed: bool = False) -> None:
        if clear_failed:
            self._failed_fingerprints.clear()
        self._wake.set()

    def _entry_fingerprint(self, entry: Path) -> tuple[int, float]:
        if entry.is_file():
            vols = collect_related_volumes(entry) if is_archive_file(entry) else [entry]
            total_size = 0
            max_mtime = 0.0
            for v in vols:
                try:
                    st = v.stat()
                    total_size += st.st_size
                    max_mtime = max(max_mtime, st.st_mtime)
                except OSError:
                    pass
            return total_size, max_mtime
        total_size = 0
        max_mtime = 0.0
        for root, _, files in os.walk(entry):
            for fn in files:
                fp = Path(root) / fn
                try:
                    st = fp.stat()
                    total_size += st.st_size
                    max_mtime = max(max_mtime, st.st_mtime)
                except OSError:
                    pass
        return total_size, max_mtime

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._scan_once()
            except Exception as exc:
                logger.exception("Inbox scan error: %s", exc)
            self._wake.wait(timeout=self.settings.inbox_poll_interval)
            self._wake.clear()

    def _scan_once(self) -> None:
        inbox = self.settings.inbox_dir
        if not inbox.is_dir():
            return
        now = time.time()
        present_keys: set[str] = set()

        for entry in sorted(inbox.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_file() and is_secondary_volume(entry.name):
                continue

            key = str(entry)
            present_keys.add(key)
            size, mtime = self._entry_fingerprint(entry)

            if self._failed_fingerprints.get(key) == (size, mtime):
                continue

            prev = self._seen_fingerprints.get(key)
            if prev is None or prev[0] != size or prev[1] != mtime:
                self._seen_fingerprints[key] = (size, mtime, now)
                continue

            if now - prev[2] < self.settings.inbox_stable_seconds:
                continue

            # 已稳定，开始处理
            self._process_entry(entry, (size, mtime))
            self._seen_fingerprints.pop(key, None)

        for old_key in list(self._seen_fingerprints.keys()):
            if old_key not in present_keys:
                self._seen_fingerprints.pop(old_key, None)

    def _preview_archive(self, archive_path: Path) -> tuple[str, int]:
        """零解压预检压缩包内容：返回 (verdict, total_uncompressed_bytes)。"""
        seven_z = find_7z_binary()
        if not seven_z:
            return "game", 0
        try:
            proc = subprocess.run(
                [seven_z, "l", "-slt", "-p-", str(archive_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=60,
            )
            out = (proc.stdout or "") + "\n" + (proc.stderr or "")
            low = out.lower()
            if "wrong password" in low or "can not open encrypted archive" in low or "encrypted = +" in low:
                return "encrypted", 0
            if proc.returncode != 0:
                return "error", 0

            has_game = False
            total_size = 0
            in_files = False
            for line in out.splitlines():
                if line.startswith("----------"):
                    in_files = True
                    continue
                if not in_files:
                    continue
                if line.startswith("Path = "):
                    p = line[7:].strip().replace("\\", "/").lower()
                    if (
                        p.endswith(".pkg")
                        or p.endswith("sce_sys/param.json")
                        or p.endswith("sce_sys/param.sfo")
                        or any(p.endswith(ext) for ext in IMAGE_EXTENSIONS)
                    ):
                        has_game = True
                elif line.startswith("Size = "):
                    val = line[7:].strip()
                    if val.isdigit():
                        total_size += int(val)
            return ("game" if has_game else "no_game"), total_size
        except Exception:
            return "error", 0

    def _extract_archive(
        self,
        archive_path: Path,
        target_dir: Path,
        expected_total_bytes: int = 0,
        base_offset_bytes: int = 0,
        grand_total_bytes: int = 0,
    ) -> int:
        low = archive_path.name.lower()
        seven_z = find_7z_binary()

        if seven_z:
            if expected_total_bytes <= 0:
                # 兜底用压缩包全分卷物理大小估算目标大小
                expected_total_bytes = sum(
                    v.stat().st_size for v in collect_related_volumes(archive_path) if v.exists()
                )
            total_denom = grand_total_bytes if grand_total_bytes > 0 else expected_total_bytes
            cmd = [seven_z, "x", "-y", "-p-", f"-o{target_dir}", str(archive_path)]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            stop_mon = threading.Event()

            def _monitor() -> None:
                prev_bytes = 0
                prev_ts = time.time()
                while not stop_mon.is_set() and proc.poll() is None:
                    cur_bytes = 0
                    for root, _, files in os.walk(target_dir):
                        for fn in files:
                            try:
                                cur_bytes += os.path.getsize(os.path.join(root, fn))
                            except OSError:
                                pass
                    now = time.time()
                    dt = max(0.2, now - prev_ts)
                    speed = max(0.0, (cur_bytes - prev_bytes) / dt)
                    prev_bytes, prev_ts = cur_bytes, now
                    global_cur = base_offset_bytes + cur_bytes
                    pct = min(99.5, round(global_cur / total_denom * 100.0, 1)) if total_denom > 0 else 0.0
                    if self.current_job is not None:
                        self.current_job.update(
                            {
                                "progress_percent": pct,
                                "extracted_bytes": global_cur,
                                "total_bytes": total_denom,
                                "speed_bytes_per_second": int(speed),
                            }
                        )
                    stop_mon.wait(timeout=1.2)

            mon_thread = threading.Thread(target=_monitor, daemon=True)
            mon_thread.start()
            try:
                stdout, stderr = proc.communicate(timeout=7200)
            finally:
                stop_mon.set()
                mon_thread.join(timeout=2)

            if proc.returncode == 0:
                actual_bytes = 0
                for root, _, files in os.walk(target_dir):
                    for fn in files:
                        try:
                            actual_bytes += os.path.getsize(os.path.join(root, fn))
                        except OSError:
                            pass
                if self.current_job is not None and grand_total_bytes <= 0:
                    self.current_job["progress_percent"] = 100.0
                return actual_bytes
            err = (stderr or stdout or "").strip()
            if "wrong password" in err.lower() or "encrypted" in err.lower():
                raise RuntimeError("压缩包设有解压密码，已保留原压缩包")
            raise RuntimeError(f"7z 解压失败 (code {proc.returncode}): {err[-300:]}")

        if low.endswith(".zip"):
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(target_dir)
            return expected_total_bytes

        if low.endswith((".tar", ".tar.gz", ".tgz")):
            with tarfile.open(archive_path, "r:*") as tf:
                tf.extractall(target_dir)
            return expected_total_bytes

        raise RuntimeError(f"未找到 7z 工具，无法解压 {archive_path.name}")

    def _classify_and_move(self, work_root: Path, source_stem: str) -> list[str]:
        moved_rel_paths: list[str] = []

        # 1) 优先识别散装游戏根目录（含 sce_sys/param.json 或 param.sfo）
        game_roots = find_game_roots(work_root)
        for gr in game_roots:
            dir_name = preferred_game_dirname(gr, source_stem)
            dest = unique_target(self.settings.games_dir, dir_name)
            shutil.move(str(gr), str(dest))
            moved_rel_paths.append(dest.relative_to(self.settings.data_root).as_posix())

        # 2) 识别 .pkg 文件（同目录下 ≥2 个小体积 DLC .pkg 保留统一子目录，避免冷库磁盘零散铺满）
        pkgs_by_parent: dict[Path, list[Path]] = {}
        for pkg_fp in sorted(work_root.rglob("*.pkg")):
            if pkg_fp.is_file():
                pkgs_by_parent.setdefault(pkg_fp.parent, []).append(pkg_fp)

        for parent_dir, pkg_list in pkgs_by_parent.items():
            small_dlcs = [
                p for p in pkg_list
                if p.stat().st_size < 200 * 1024 * 1024
                and (
                    "dlc" in parent_dir.name.lower()
                    or "dlc" in p.name.lower()
                    or re.search(r"(?:EP|UP|HP|JP)\d{4}-(?:PPSA|CUSA)\d{5}_\d{2}-", p.name, re.I)
                )
            ]
            dlc_dest_dir: Path | None = None
            if len(small_dlcs) >= 2:
                raw_dir = parent_dir.name if parent_dir != work_root else source_stem
                sub_name = safe_folder_name(raw_dir or "DLC_Pack")
                dlc_dest_dir = self.settings.pkg_dir / sub_name
                dlc_dest_dir.mkdir(parents=True, exist_ok=True)
            small_set = set(small_dlcs)
            for pkg_fp in pkg_list:
                target_parent = dlc_dest_dir if (dlc_dest_dir and pkg_fp in small_set) else self.settings.pkg_dir
                dest = unique_target(target_parent, pkg_fp.name)
                shutil.move(str(pkg_fp), str(dest))
                moved_rel_paths.append(dest.relative_to(self.settings.data_root).as_posix())

        # 3) 识别镜像文件 (.ffpkg / .ffpfsc / .exfat / .img 等)
        for fp in sorted(work_root.rglob("*")):
            if fp.is_file() and fp.suffix.lower() in IMAGE_EXTENSIONS:
                dest = unique_target(self.settings.games_dir, fp.name)
                shutil.move(str(fp), str(dest))
                moved_rel_paths.append(dest.relative_to(self.settings.data_root).as_posix())

        return moved_rel_paths

    def _process_entry(self, entry: Path, fp_sig: tuple[int, float]) -> None:
        job_id = self.db.create_inbox_job(entry.name, str(entry))
        work_dir = self.settings.inbox_dir / f".work_{job_id}"
        self.current_job = {
            "id": str(job_id),
            "source_name": entry.name,
            "progress_percent": 0.0,
            "extracted_bytes": 0,
            "total_bytes": 0,
            "speed_bytes_per_second": 0,
        }

        try:
            moved: list[str] = []
            deleted_archive = False

            if entry.is_file() and is_archive_file(entry):
                verdict, exp_bytes = self._preview_archive(entry)
                if verdict == "encrypted":
                    raise RuntimeError("压缩包设有解压密码，已保留原压缩包")
                work_dir.mkdir(parents=True, exist_ok=True)
                self._extract_archive(entry, work_dir, expected_total_bytes=exp_bytes)
                moved = self._classify_and_move(work_dir, entry.stem)
                if not moved:
                    raise RuntimeError("压缩包内未识别到 .pkg、游戏目录(sce_sys)或镜像文件，已保留原压缩包")

                if self.settings.delete_archive_after_extract:
                    for vol in collect_related_volumes(entry):
                        if vol.exists():
                            vol.unlink()
                    deleted_archive = True

            elif entry.is_file() and entry.suffix.lower() == ".pkg":
                dest = unique_target(self.settings.pkg_dir, entry.name)
                shutil.move(str(entry), str(dest))
                moved.append(dest.relative_to(self.settings.data_root).as_posix())

            elif entry.is_file() and entry.suffix.lower() in IMAGE_EXTENSIONS:
                dest = unique_target(self.settings.games_dir, entry.name)
                shutil.move(str(entry), str(dest))
                moved.append(dest.relative_to(self.settings.data_root).as_posix())

            elif entry.is_dir():
                moved = self._classify_and_move(entry, entry.name)
                if not moved:
                    # 递归查找目录内嵌的首卷/独立压缩包（如文件夹里包着 .part01.rar ~ .part12.rar）
                    nested_archives = [
                        p
                        for p in sorted(entry.rglob("*"))
                        if p.is_file()
                        and not p.name.startswith(".")
                        and is_archive_file(p)
                        and not is_secondary_volume(p.name)
                    ]
                    encrypted_found: list[str] = []
                    valid_archives: list[tuple[Path, int]] = []
                    for arc in nested_archives:
                        verdict, exp_bytes = self._preview_archive(arc)
                        if verdict == "encrypted":
                            encrypted_found.append(arc.name)
                            continue
                        if verdict != "game":
                            continue
                        if exp_bytes <= 0:
                            exp_bytes = sum(
                                v.stat().st_size for v in collect_related_volumes(arc) if v.exists()
                            )
                        valid_archives.append((arc, exp_bytes))

                    grand_total = sum(sz for _, sz in valid_archives)
                    extracted_acc = 0
                    for idx_arc, (arc, exp_bytes) in enumerate(valid_archives, 1):
                        if self.current_job is not None and len(valid_archives) > 1:
                            self.current_job["source_name"] = f"{entry.name} ({idx_arc}/{len(valid_archives)})"
                        arc_work = self.settings.inbox_dir / f".work_{job_id}_{arc.stem[:24]}"
                        arc_work.mkdir(parents=True, exist_ok=True)
                        try:
                            got_bytes = self._extract_archive(
                                arc,
                                arc_work,
                                expected_total_bytes=exp_bytes,
                                base_offset_bytes=extracted_acc,
                                grand_total_bytes=grand_total,
                            )
                            extracted_acc += got_bytes or exp_bytes
                            arc_moved = self._classify_and_move(arc_work, arc.stem)
                            if arc_moved:
                                moved.extend(arc_moved)
                                if self.settings.delete_archive_after_extract:
                                    for vol in collect_related_volumes(arc):
                                        if vol.exists():
                                            vol.unlink()
                                    deleted_archive = True
                        finally:
                            shutil.rmtree(arc_work, ignore_errors=True)
                    if self.current_job is not None and valid_archives:
                        self.current_job["progress_percent"] = 100.0

                    if not moved:
                        if encrypted_found:
                            raise RuntimeError(f"压缩包设有解压密码 ({', '.join(encrypted_found[:2])})，已保留原文件")
                        raise RuntimeError("目录内未发现 .pkg、sce_sys 或镜像文件，未移动")

                # 仅当源目录内没有剩余压缩包/游戏大文件时，清理空或仅剩广告图的源目录
                remaining_important = [
                    p
                    for p in entry.rglob("*")
                    if p.is_file() and (is_archive_file(p) or p.stat().st_size > 10 * 1024 * 1024)
                ]
                if not remaining_important:
                    try:
                        shutil.rmtree(entry)
                    except OSError:
                        pass
            else:
                raise RuntimeError(f"不支持自动入库的文件类型: {entry.name}")

            msg = f"已归档 {len(moved)} 项，可传输至 PS5" + ("（原压缩包已自动删除）" if deleted_archive else "")
            self.db.finish_inbox_job(
                job_id=job_id,
                status="completed",
                message=msg,
                output_rel_path=", ".join(moved),
                archive_deleted=deleted_archive,
            )
            self.on_library_changed()

        except Exception as exc:
            logger.warning("Inbox job %s failed (%s): %s", job_id, entry.name, exc)
            self._failed_fingerprints[str(entry)] = fp_sig
            self.db.finish_inbox_job(
                job_id=job_id,
                status="failed",
                message=str(exc),
                archive_deleted=False,
            )
        finally:
            self.current_job = None
            if work_dir.exists():
                shutil.rmtree(work_dir, ignore_errors=True)
