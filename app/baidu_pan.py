from __future__ import annotations

import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .db import VaultDB

logger = logging.getLogger("ps5_vault.baidu")

SHARE_URL_RE = re.compile(r"(https?://pan\.baidu\.com/s/[A-Za-z0-9_-]+(?:\?pwd=[A-Za-z0-9]{4})?)", re.IGNORECASE)
PWD_PARAM_RE = re.compile(r"[?&]pwd=([A-Za-z0-9]{4})\b", re.IGNORECASE)
PWD_TEXT_RE = re.compile(r"(?:提取码|密码|pwd)\s*[:：=]?\s*([A-Za-z0-9]{4})\b", re.IGNORECASE)
PROGRESS_RE = re.compile(
    r"(?P<done>[\d.]+\s*[KMGTP]?i?B)\s*/\s*(?P<total>[\d.]+\s*[KMGTP]?i?B)\s+(?P<speed>[\d.]+\s*[KMGTP]?i?B/s)(?:.*?left\s+(?P<left>[^\.]+))?",
    re.IGNORECASE,
)
PROGRESS_PCT_RE = re.compile(
    r"(?P<done>[\d.]+\s*[KMGTP]?i?B)\s*/\s*(?P<total>[\d.]+\s*[KMGTP]?i?B)\s*\((?P<pct>[\d.]+)%\).*?(?P<speed>[\d.]+\s*[KMGTP]?i?B/s)",
    re.IGNORECASE,
)


def parse_human_bytes(text: str) -> float:
    m = re.match(r"^\s*([\d.]+)\s*([KMGTP]?)i?B\s*$", text or "", re.IGNORECASE)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).upper()
    mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}.get(unit, 1)
    return val * mult


def format_human_bytes(num_bytes: float) -> str:
    n = max(0.0, float(num_bytes or 0.0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            return f"{n:.2f}{unit}" if unit in ("GB", "TB") else f"{n:.1f}{unit}"
        n /= 1024.0
    return "0B"


def format_eta(seconds: float) -> str:
    sec = int(max(0.0, seconds))
    if sec < 60:
        return f"{sec}s"
    mins, s = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m{s:02d}s"
    hrs, m = divmod(mins, 60)
    return f"{hrs}h{m:02d}m"
LS_LINE_RE = re.compile(
    r"^\s*(?P<idx>\d+)\s+(?P<size>-|[\d.]+[KMGTP]?B)\s+(?P<date>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+(?P<name>.+?)\s*$"
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def parse_share_input(raw_text: str, explicit_code: str = "") -> tuple[str, str]:
    text = (raw_text or "").strip()
    m = SHARE_URL_RE.search(text)
    url = m.group(1) if m else text
    code = (explicit_code or "").strip()
    if not code:
        pm = PWD_PARAM_RE.search(url)
        if pm:
            code = pm.group(1)
        else:
            tm = PWD_TEXT_RE.search(text)
            if tm:
                code = tm.group(1)
    return url, code


def unique_inbox_dest(inbox_dir: Path, name: str) -> Path:
    cand = inbox_dir / name
    if not cand.exists():
        return cand
    p = Path(name)
    idx = 2
    while True:
        alt = inbox_dir / (f"{p.stem}_{idx}{p.suffix}" if p.suffix else f"{name}_{idx}")
        if not alt.exists():
            return alt
        idx += 1


class BaiduPanManager:
    def __init__(
        self,
        settings: Settings,
        db: VaultDB,
        on_downloaded_to_inbox: Callable[[], None],
    ) -> None:
        self.settings = settings
        self.db = db
        self.on_downloaded_to_inbox = on_downloaded_to_inbox
        self._cmd_lock = threading.RLock()
        self._dl_queue: queue.Queue[tuple[int, str, str]] = queue.Queue()
        self._stop = threading.Event()
        self._dl_thread: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self._active_proc: subprocess.Popen[str] | None = None
        self._cancel_requested = False
        self.active_job_id: int | None = None
        self._status_cache: tuple[dict[str, Any], float] = ({}, 0.0)

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["BAIDUPCS_GO_CONFIG_DIR"] = str(self.settings.baidupcs_config_dir)
        # 百度网盘 SVIP 强制走直连，绝不误走代理
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env.pop(k, None)
        env["NO_PROXY"] = "*"
        return env

    def _binary_ready(self) -> bool:
        return Path(self.settings.baidupcs_bin).is_file()

    def _run_pcs(self, args: list[str], timeout: float = 30.0) -> tuple[int, str]:
        if not self._binary_ready():
            raise RuntimeError(f"未找到 BaiduPCS-Go ({self.settings.baidupcs_bin})")
        with self._cmd_lock:
            proc = subprocess.run(
                [self.settings.baidupcs_bin, *args],
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            out = strip_ansi((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            return proc.returncode, out

    def get_settings(self) -> dict[str, Any]:
        cached = self.db.get_cache("baidu_settings")
        cfg = {
            "remote_dir": self.settings.baidu_default_remote_dir,
            "auto_sync": False,
            "delete_remote_after_download": False,
            "parallel": 16,
            "mode": "locate",
        }
        if cached:
            cfg.update({k: v for k, v in cached[0].items() if k in cfg})
        return cfg

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        cfg = self.get_settings()
        if "remote_dir" in patch and str(patch["remote_dir"]).strip():
            rd = "/" + str(patch["remote_dir"]).strip().strip("/")
            cfg["remote_dir"] = rd or "/ps5"
        if "auto_sync" in patch:
            cfg["auto_sync"] = bool(patch["auto_sync"])
        if "delete_remote_after_download" in patch:
            cfg["delete_remote_after_download"] = bool(patch["delete_remote_after_download"])
        if "parallel" in patch:
            cfg["parallel"] = max(1, min(64, int(patch["parallel"])))
        if "mode" in patch and patch["mode"] in ("locate", "pcs", "stream"):
            cfg["mode"] = patch["mode"]
        self.db.set_cache("baidu_settings", cfg)
        return cfg

    def start(self) -> None:
        self._stop.clear()
        # 启动自愈：将上次容器重启/异常中断遗留的僵尸 running/queued 任务标记为 cancelled，保留断点文件供续传
        stale = self.db.cancel_active_baidu_jobs("服务重启中断（已保留已下载断点，可点击「▶ 续传」）")
        if stale:
            logger.info("Marked stale Baidu jobs as cancelled on startup: %s", stale)
        if not self._dl_thread or not self._dl_thread.is_alive():
            self._dl_thread = threading.Thread(target=self._download_loop, name="baidu-dl", daemon=True)
            self._dl_thread.start()
        if not self._poll_thread or not self._poll_thread.is_alive():
            self._poll_thread = threading.Thread(target=self._auto_sync_loop, name="baidu-poll", daemon=True)
            self._poll_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._active_proc and self._active_proc.poll() is None:
            try:
                self._active_proc.terminate()
            except OSError:
                pass

    def get_account_status(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        cached_val, cached_ts = self._status_cache
        if not force and cached_val and now - cached_ts < 15.0:
            return cached_val

        info: dict[str, Any] = {
            "binary_ready": self._binary_ready(),
            "logged_in": False,
            "username": "",
            "uid": "",
            "quota_used": "",
            "quota_total": "",
            "error": "",
        }
        if not info["binary_ready"]:
            info["error"] = "BaiduPCS-Go 未安装"
            return info

        try:
            code, out = self._run_pcs(["who"], timeout=12.0)
            m_uid = re.search(r"uid:\s*(\d+)", out, re.IGNORECASE)
            m_user = re.search(r"用户名:\s*([^\s,，]+)", out)
            if code == 0 and m_uid and m_uid.group(1) != "0":
                info["logged_in"] = True
                info["uid"] = m_uid.group(1)
                info["username"] = m_user.group(1) if m_user else f"UID:{m_uid.group(1)}"
                _, qout = self._run_pcs(["quota"], timeout=12.0)
                m_used = re.search(r"已用:\s*([^,\n]+)", qout)
                m_total = re.search(r"总空间:\s*([^,\n]+)", qout)
                if m_used:
                    info["quota_used"] = m_used.group(1).strip()
                if m_total:
                    info["quota_total"] = m_total.group(1).strip()
        except Exception as exc:
            info["error"] = str(exc)

        self._status_cache = (info, now)
        return info

    def login(self, *, cookies: str = "", bduss: str = "", stoken: str = "") -> dict[str, Any]:
        cookies = (cookies or "").strip()
        bduss = (bduss or "").strip()
        stoken = (stoken or "").strip()

        if cookies:
            args = ["login", f"-cookies={cookies}"]
        elif bduss:
            args = ["login", f"-bduss={bduss}"]
            if stoken:
                args.append(f"-stoken={stoken}")
        else:
            raise ValueError("请提供完整的浏览器 Cookies 或 BDUSS（建议同时提供 STOKEN）")

        code, out = self._run_pcs(args, timeout=25.0)
        if code != 0 or "登录成功" not in out:
            raise RuntimeError(f"百度网盘登录失败：{out[-300:] or '请检查 Cookie/BDUSS 是否有效'}")

        # 登录后调优 SVIP 并发与默认下载临时目录
        try:
            self._run_pcs(
                [
                    "config",
                    "set",
                    "-max_parallel",
                    "64",
                    "-cache_size",
                    "64KB",
                    "-savedir",
                    str(self.settings.downloading_dir),
                ],
                timeout=10.0,
            )
        except Exception:
            pass

        self._status_cache = ({}, 0.0)
        return self.get_account_status(force=True)

    def logout(self) -> dict[str, Any]:
        try:
            self._run_pcs(["logout", "-y"], timeout=10.0)
        except Exception:
            pass
        cfg_file = self.settings.baidupcs_config_dir / "pcs_config.json"
        if cfg_file.exists():
            try:
                cfg_file.unlink()
            except OSError:
                pass
        self._status_cache = ({}, 0.0)
        return self.get_account_status(force=True)

    def locate_file(self, remote_path: str) -> tuple[str, str]:
        """获取百度网盘单文件的 SVIP 直链与所需 User-Agent（不落盘，用于 16KB Range 远程透视）。"""
        clean = (remote_path or "").strip()
        if not clean.startswith("/"):
            clean = "/" + clean
        rc, out = self._run_pcs(["locate", clean], timeout=20.0)
        if rc != 0:
            return "", ""
        m_url = re.search(r"(https?://\S+)", out)
        if not m_url:
            return "", ""
        m_ua = re.search(r"User-Agent\s*设置为\s*[:：]\s*(.+)", out)
        ua = m_ua.group(1).strip() if m_ua else "netdisk;P2SP;3.0.0.8;netdisk;"
        return m_url.group(1).strip(), ua

    def list_remote_dir(self, path: str | None = None) -> dict[str, Any]:
        acct = self.get_account_status()
        if not acct["logged_in"]:
            raise RuntimeError("请先登录百度网盘账号")
        target = (path or self.get_settings()["remote_dir"]).strip() or "/ps5"
        if not target.startswith("/"):
            target = "/" + target
        code, out = self._run_pcs(["ls", target], timeout=25.0)
        if code != 0 and ("不存在" in out or "失败" in out):
            raise RuntimeError(f"读取网盘目录 {target} 失败：{out[-240:]}")

        items: list[dict[str, Any]] = []
        for line in out.splitlines():
            m = LS_LINE_RE.match(line)
            if not m:
                continue
            raw_name = m.group("name").strip()
            is_dir = raw_name.endswith("/") or m.group("size") == "-"
            clean_name = raw_name.rstrip("/")
            if not clean_name:
                continue
            full_path = f"{target.rstrip('/')}/{clean_name}"
            remote_key = f"{full_path}|{m.group('size')}"
            items.append(
                {
                    "name": clean_name,
                    "path": full_path,
                    "is_dir": is_dir,
                    "size_text": "文件夹" if is_dir else m.group("size"),
                    "modified": m.group("date"),
                    "already_downloaded": self.db.is_baidu_seen(remote_key) or self.db.is_baidu_seen(full_path),
                    "remote_key": remote_key,
                }
            )
        return {"path": target, "items": items, "raw_hint": "" if items else out[-240:]}

    def enqueue_download(
        self, remote_paths: list[str], merge: bool = False, label: str = ""
    ) -> list[int]:
        acct = self.get_account_status()
        if not acct["logged_in"]:
            raise RuntimeError("请先登录百度网盘账号")
        cleaned: list[str] = []
        for rp in remote_paths:
            c = (rp or "").strip()
            if not c:
                continue
            if not c.startswith("/"):
                c = "/" + c
            if c not in cleaned:
                cleaned.append(c)
        if not cleaned:
            return []

        active_paths = {
            j["remote_path"]
            for j in self.db.list_baidu_jobs(limit=30)
            if j["status"] in ("queued", "running", "moving")
        }

        if merge and len(cleaned) > 1:
            joined = "\n".join(cleaned)
            if joined in active_paths:
                return []
            first_name = Path(cleaned[0].rstrip("/")).name or cleaned[0]
            grp_label = (label or "").strip() or f"{first_name} 等 {len(cleaned)} 项"
            jid = self.db.create_baidu_job("download", grp_label, joined, status="queued")
            self._dl_queue.put((jid, joined, f"job_{jid}"))
            return [jid]

        job_ids: list[int] = []
        for clean in cleaned:
            if clean in active_paths:
                continue
            active_paths.add(clean)
            item_label = Path(clean.rstrip("/")).name or clean
            jid = self.db.create_baidu_job("download", item_label, clean, status="queued")
            self._dl_queue.put((jid, clean, f"job_{jid}"))
            job_ids.append(jid)
        return job_ids

    def resume_download(self, job_id: int) -> dict[str, Any]:
        """断点续传已中断或已停止的下载任务（优先复用原 job 临时目录里已下好的分卷）。"""
        acct = self.get_account_status()
        if not acct["logged_in"]:
            raise RuntimeError("请先登录百度网盘账号")
        job = self.db.get_baidu_job(job_id)
        if not job or job.get("job_type") != "download":
            raise ValueError("未找到可续传的下载任务")
        if job["status"] in ("running", "queued", "moving"):
            raise ValueError("该任务已在队列或下载中")
        remote_path = (job.get("remote_path") or "").strip()
        if not remote_path:
            raise ValueError("任务缺少远端路径，无法续传")

        stage_name = f"job_{job_id}"
        reuse_exists = (self.settings.downloading_dir / stage_name).is_dir()
        self.db.update_baidu_job(
            job_id,
            status="queued",
            speed_text="",
            message="正在断点续传（将跳过已下完分卷）..." if reuse_exists else "已重新加入下载队列...",
        )
        self._dl_queue.put((job_id, remote_path, stage_name))
        return {
            "ok": True,
            "job_id": job_id,
            "resumed_from_stage": reuse_exists,
            "message": f"已启动「{job['source_label']}」断点续传" if reuse_exists else f"已重新加入下载队列：{job['source_label']}",
        }

    def transfer_share(
        self, share_text: str, extract_code: str = "", auto_download: bool = True
    ) -> dict[str, Any]:
        acct = self.get_account_status()
        if not acct["logged_in"]:
            raise RuntimeError("请先登录百度网盘账号")

        url, code = parse_share_input(share_text, extract_code)
        if "pan.baidu.com" not in url.lower() and not url.lower().startswith("bdpan://"):
            raise ValueError("未识别到有效的百度网盘分享链接（pan.baidu.com/s/...）")

        remote_dir = self.get_settings()["remote_dir"]
        jid = self.db.create_baidu_job("transfer", url, remote_dir, status="running")

        try:
            # 转存前快照 /ps5 目录
            before_paths: set[str] = set()
            try:
                before = self.list_remote_dir(remote_dir)
                before_paths = {it["path"] for it in before["items"]}
            except Exception:
                pass

            # 切换当前目录到 /ps5 再转存
            self._run_pcs(["cd", remote_dir], timeout=15.0)
            args = ["transfer", url]
            if code:
                args.append(code)
            rc, out = self._run_pcs(args, timeout=40.0)

            low = out.lower()
            if any(k in low for k in ("验证码", "vcode", "captcha", "验证")) or "errno" in low:
                msg = (
                    "百度分享转存接口触发了风控/验证码。请直接在手机或电脑百度网盘 App 打开链接"
                    f"「保存到我的网盘 → {remote_dir}」，NAS 即可直接高速拉取。"
                )
                self.db.update_baidu_job(jid, status="failed", message=msg, finished=True)
                raise RuntimeError(msg)

            if rc != 0 or ("失败" in out and "成功" not in out):
                msg = f"转存失败：{out[-260:]}"
                self.db.update_baidu_job(jid, status="failed", message=msg, finished=True)
                raise RuntimeError(msg)

            # 对比转存后的新增条目
            after = self.list_remote_dir(remote_dir)
            new_items = [it for it in after["items"] if it["path"] not in before_paths]
            dl_ids: list[int] = []
            if auto_download and new_items:
                dl_ids = self.enqueue_download([it["path"] for it in new_items])

            msg = f"已转存至 {remote_dir}" + (
                f"，自动加入下载队列（{len(dl_ids)} 项）" if dl_ids else "（请在目录列表选择下载）"
            )
            self.db.update_baidu_job(jid, status="completed", progress_percent=100, message=msg, finished=True)
            return {
                "ok": True,
                "job_id": jid,
                "remote_dir": remote_dir,
                "new_items": new_items,
                "download_job_ids": dl_ids,
                "message": msg,
            }
        except Exception:
            raise

    def cancel_active_download(self) -> bool:
        killed_proc = False
        self._cancel_requested = True
        proc = self._active_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                killed_proc = True
            except OSError:
                pass
        # 排空尚未开始的内存队列
        while True:
            try:
                self._dl_queue.get_nowait()
            except queue.Empty:
                break
        # 强制清理数据库中所有 running/queued/moving 状态（含重启遗留僵尸任务）
        cancelled_ids = self.db.cancel_active_baidu_jobs("已手动停止（可点击「▶ 续传」继续下载）")
        return killed_proc or bool(cancelled_ids)

    def _download_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job_id, remote_path, stage_name = self._dl_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._cancel_requested = False
                self._execute_download(job_id, remote_path, stage_name=stage_name)
            except Exception as exc:
                if self._cancel_requested:
                    self.db.update_baidu_job(
                        job_id,
                        status="cancelled",
                        speed_text="",
                        message="已手动停止（已保留断点文件，可点击「▶ 续传」）",
                        finished=True,
                    )
                else:
                    logger.exception("Baidu download job %s failed: %s", job_id, exc)
                    self.db.update_baidu_job(job_id, status="failed", message=str(exc), finished=True)
            finally:
                self.active_job_id = None
                self._active_proc = None
                self._cancel_requested = False

    def _calc_remote_totals(self, remote_path: str, max_dirs: int = 40) -> tuple[int, int]:
        """预计算远端文件或目录的总字节数与总文件数，用于多卷/多文件全局总进度。"""
        clean = (remote_path or "").strip().rstrip("/") or "/"
        # 1) 先用 meta 快速判断是单文件还是目录
        try:
            rc, out = self._run_pcs(["meta", clean], timeout=15.0)
            if rc == 0 and out:
                is_dir = False
                exact_bytes = 0
                for line in out.splitlines():
                    low = line.strip()
                    if "类型" in low and "目录" in low:
                        is_dir = True
                    m_sz = re.search(r"文件大小\s+(\d+)\s*,", low)
                    if m_sz:
                        exact_bytes = int(m_sz.group(1))
                    elif "文件大小" in low and exact_bytes == 0:
                        m_h = re.search(r"([\d.]+\s*[KMGTP]?B)", low, re.IGNORECASE)
                        if m_h:
                            exact_bytes = int(parse_human_bytes(m_h.group(1)))
                if not is_dir and exact_bytes > 0:
                    return exact_bytes, 1
        except Exception:
            pass

        # 2) 目录递归 ls 汇总所有子文件大小（最多遍历 max_dirs 个目录，避免大树超时）
        total_bytes = 0
        file_count = 0
        visited = 0
        pending = [clean]
        t0 = time.time()
        while pending and visited < max_dirs and (time.time() - t0) < 20.0:
            cur = pending.pop(0)
            visited += 1
            try:
                rc, out = self._run_pcs(["ls", cur], timeout=15.0)
                if rc != 0:
                    continue
                for line in out.splitlines():
                    m = LS_LINE_RE.match(line)
                    if not m:
                        continue
                    raw_name = m.group("name").strip()
                    sz_str = m.group("size").strip()
                    if raw_name.endswith("/") or sz_str == "-":
                        sub_name = raw_name.rstrip("/")
                        if sub_name:
                            pending.append(f"{cur.rstrip('/')}/{sub_name}")
                    else:
                        total_bytes += int(parse_human_bytes(sz_str))
                        file_count += 1
            except Exception:
                continue
        return total_bytes, file_count

    @staticmethod
    def _scan_stage_finished(stage_dir: Path) -> tuple[int, int]:
        """统计 stage_dir 中已 100% 下完的文件总字节数与个数（排除含 .BaiduPCS-Go-downloading 伴生文件的在传文件）。"""
        done_bytes = 0
        done_files = 0
        try:
            for root, _, files in os.walk(stage_dir):
                fset = set(files)
                for fn in files:
                    if fn.endswith(".BaiduPCS-Go-downloading"):
                        continue
                    if (fn + ".BaiduPCS-Go-downloading") in fset:
                        continue
                    try:
                        done_bytes += os.path.getsize(os.path.join(root, fn))
                        done_files += 1
                    except OSError:
                        pass
        except OSError:
            pass
        return done_bytes, done_files

    def _execute_download(self, job_id: int, remote_path: str, stage_name: str = "") -> None:
        self.active_job_id = job_id
        cfg = self.get_settings()
        stage_dir = self.settings.downloading_dir / (stage_name or f"job_{job_id}")
        resuming = stage_dir.is_dir() and any(stage_dir.iterdir())
        stage_dir.mkdir(parents=True, exist_ok=True)

        target_paths = [p.strip() for p in (remote_path or "").splitlines() if p.strip()]
        if not target_paths:
            raise RuntimeError("下载路径为空")

        display_target = target_paths[0] if len(target_paths) == 1 else f"{len(target_paths)} 个选中项"
        self.db.update_baidu_job(
            job_id,
            status="running",
            progress_percent=0,
            message=f"正在统计 {display_target} 总体积与断点进度...",
        )

        remote_total_bytes = 0
        remote_file_count = 0
        for tp in target_paths:
            tb, fc = self._calc_remote_totals(tp)
            remote_total_bytes += tb
            remote_file_count += fc

        pre_done_bytes, pre_done_files = self._scan_stage_finished(stage_dir) if resuming else (0, 0)
        init_pct = round(min(99.0, pre_done_bytes / remote_total_bytes * 100.0), 1) if (remote_total_bytes > 0 and pre_done_bytes > 0) else 0.0
        init_size_txt = (
            f"{format_human_bytes(pre_done_bytes)} / {format_human_bytes(remote_total_bytes)}"
            if remote_total_bytes > 0
            else ""
        )
        if resuming and pre_done_bytes > 0:
            init_msg = f"断点续传中（已有 {format_human_bytes(pre_done_bytes)} · {pre_done_files}/{remote_file_count} 卷）..."
        elif remote_total_bytes > 0 and remote_file_count > 1:
            init_msg = f"SVIP 开始高速拉取（共 {remote_file_count} 个文件，总计 {format_human_bytes(remote_total_bytes)}）..."
        else:
            init_msg = f"SVIP 正在高速拉取 {display_target}..."
        self.db.update_baidu_job(
            job_id,
            status="running",
            progress_percent=init_pct,
            size_text=init_size_txt,
            message=init_msg,
        )

        # 不传 --ow，使 BaiduPCS-Go 原生支持跳过已完整分卷与 .BaiduPCS-Go-downloading 断点续传
        cmd = [
            self.settings.baidupcs_bin,
            "d",
            "--saveto",
            str(stage_dir),
            "--mode",
            str(cfg.get("mode", "locate")),
            "-p",
            str(cfg.get("parallel", 16)),
            *target_paths,
        ]

        tail_lines: list[str] = []
        last_db_push = 0.0
        proc = subprocess.Popen(
            cmd,
            env=self._env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            errors="ignore",
        )
        self._active_proc = proc

        assert proc.stdout is not None
        buf = ""
        while True:
            ch = proc.stdout.read(1)
            if not ch:
                if proc.poll() is not None:
                    break
                continue
            if ch in ("\r", "\n"):
                line = strip_ansi(buf).strip()
                buf = ""
                if not line:
                    continue
                tail_lines.append(line)
                if len(tail_lines) > 25:
                    tail_lines.pop(0)
                pm = PROGRESS_RE.search(line)
                pm2 = None if pm else PROGRESS_PCT_RE.search(line)
                now = time.time()
                if (pm or pm2) and now - last_db_push >= 0.8:
                    last_db_push = now
                    m = pm or pm2
                    assert m is not None
                    done_s = m.group("done").strip()
                    total_s = m.group("total").strip()
                    speed_s = m.group("speed").strip()
                    d_b = parse_human_bytes(done_s)
                    t_b = parse_human_bytes(total_s)
                    speed_bps = parse_human_bytes(re.sub(r"/s$", "", speed_s, flags=re.IGNORECASE))

                    if remote_total_bytes > 0 and remote_file_count > 1:
                        fin_bytes, fin_files = self._scan_stage_finished(stage_dir)
                        global_done = min(float(remote_total_bytes), fin_bytes + d_b)
                        pct = (global_done / remote_total_bytes * 100.0) if remote_total_bytes > 0 else 0.0
                        rem_b = max(0.0, remote_total_bytes - global_done)
                        eta_s = format_eta(rem_b / speed_bps) if speed_bps > 1024 else ""
                        cur_idx = min(remote_file_count, fin_files + 1)
                        size_text = f"{format_human_bytes(global_done)} / {format_human_bytes(remote_total_bytes)}"
                        msg = f"总进度 第 {cur_idx}/{remote_file_count} 卷 · {speed_s}" + (
                            f" · 总剩余 {eta_s}" if eta_s else ""
                        )
                    else:
                        if pm2:
                            try:
                                pct = float(pm2.group("pct"))
                            except ValueError:
                                pct = 0.0
                            left_s = ""
                        else:
                            pct = (d_b / t_b * 100.0) if t_b > 0 else 0.0
                            left_s = (pm.group("left") or "").strip().rstrip(".")
                        size_text = f"{done_s} / {total_s}"
                        msg = f"正在下载 · {speed_s}" + (f" · 剩余 {left_s}" if left_s else "")

                    self.db.update_baidu_job(
                        job_id,
                        status="running",
                        progress_percent=min(99.5, round(pct, 1)),
                        speed_text=speed_s,
                        size_text=size_text,
                        message=msg,
                    )
            else:
                buf += ch

        rc = proc.wait()
        if self._cancel_requested:
            self.db.update_baidu_job(
                job_id,
                status="cancelled",
                speed_text="",
                message="已手动停止（已保留断点文件，可点击「▶ 续传」）",
                finished=True,
            )
            return
        if rc != 0:
            err = " | ".join(tail_lines[-4:]) or f"退出码 {rc}"
            raise RuntimeError(f"下载失败：{err[-280:]}")

        # 查找实际下载落盘的文件/目录（BaiduPCS-Go 会在 stage_dir 下创建文件或同名目录）
        produced = [p for p in stage_dir.iterdir() if not p.name.startswith(".")]
        if not produced:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise RuntimeError("下载结束但未发现落盘文件（可能触发了限流或权限错误）：" + " | ".join(tail_lines[-3:]))

        self.db.update_baidu_job(
            job_id,
            status="moving",
            progress_percent=99.5,
            message="下载校验完成，正在移入 Inbox 触发自动解压...",
        )

        moved_names: list[str] = []
        for item in produced:
            dst = unique_inbox_dest(self.settings.inbox_dir, item.name)
            shutil.move(str(item), str(dst))
            moved_names.append(dst.name)

        shutil.rmtree(stage_dir, ignore_errors=True)
        for tp in target_paths:
            self.db.mark_baidu_seen(tp)
            self.db.mark_baidu_seen(f"{tp}|-")

        deleted_remote = False
        if cfg.get("delete_remote_after_download"):
            try:
                rm_rc, _ = self._run_pcs(["rm", *target_paths], timeout=25.0)
                deleted_remote = rm_rc == 0
            except Exception:
                pass

        done_msg = f"已移入 Inbox ({', '.join(moved_names)})，等待自动解压入冷库" + (
            "（网盘源文件已清理）" if deleted_remote else ""
        )
        self.db.update_baidu_job(
            job_id,
            status="completed",
            progress_percent=100.0,
            message=done_msg,
            finished=True,
        )
        self.on_downloaded_to_inbox()

    def _auto_sync_loop(self) -> None:
        while not self._stop.is_set():
            try:
                cfg = self.get_settings()
                if cfg.get("auto_sync") and self.get_account_status().get("logged_in"):
                    listing = self.list_remote_dir(cfg["remote_dir"])
                    new_paths = []
                    for it in listing["items"]:
                        if not it["already_downloaded"] and not self.db.is_baidu_seen(it["path"]):
                            new_paths.append(it["path"])
                            self.db.mark_baidu_seen(it["remote_key"])
                            self.db.mark_baidu_seen(it["path"])
                    if new_paths:
                        self.enqueue_download(new_paths)
            except Exception as exc:
                logger.debug("Baidu auto_sync tick skipped: %s", exc)
            self._stop.wait(timeout=60.0)
