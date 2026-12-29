from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .metadata import TITLE_ID_RE


class MockShadowMountState:
    """严格遵循 ShadowMountPlus docs/openapi.yaml 的轻量联调模拟器。"""

    def __init__(self) -> None:
        now = int(time.time())
        self.games: list[dict[str, Any]] = [
            {
                "path": "/data/homebrew/PPSA00001_HomebrewDemo",
                "runtime_path": "/data/homebrew/PPSA00001_HomebrewDemo",
                "backport_path": "",
                "source_type": "folder",
                "image_type": "",
                "platform": "PS5",
                "title_id": "PPSA00001",
                "content_id": "HB0001-PPSA00001_00-HOMEBREWDEMO0001",
                "title_name": "[Mock] 自制工具示例 (Itemzflow)",
                "version": "01.000.000",
                "last_access_time": now - 3600,
                "install_time": now - 86400,
                "icon_url": "",
                "app_db_size_bytes": 185 * 1024 * 1024,
                "installed": True,
                "managed": True,
                "mounted": True,
                "image_backed": False,
                "source_available": True,
                "installed_pkg": False,
                "can_uninstall": True,
                "can_manage_source": True,
                "can_toggle_fakelib": True,
                "ignore_global_fakelib": False,
                "fakelib_mode": "auto",
                "fakelib_mode_override": False,
                "fakelib_default_mode": "auto",
                "fakelib_enabled": False,
                "fakelib_effective_enabled": False,
            },
            {
                "path": "/user/app/CUSA00002/app.pkg",
                "runtime_path": "",
                "backport_path": "",
                "source_type": "pkg",
                "image_type": "",
                "platform": "PS4",
                "title_id": "CUSA00002",
                "content_id": "HB0001-CUSA00002_00-RETROARCHDEMO002",
                "title_name": "[Mock] RetroArch 示例包",
                "version": "01.02",
                "last_access_time": now - 7200,
                "install_time": now - 172800,
                "icon_url": "",
                "app_db_size_bytes": 420 * 1024 * 1024,
                "installed": True,
                "managed": True,
                "mounted": False,
                "image_backed": False,
                "source_available": True,
                "installed_pkg": True,
                "can_uninstall": True,
                "can_manage_source": False,
                "can_toggle_fakelib": False,
                "ignore_global_fakelib": False,
                "fakelib_mode": "off",
                "fakelib_mode_override": False,
                "fakelib_default_mode": "off",
                "fakelib_enabled": False,
                "fakelib_effective_enabled": False,
            },
        ]
        self.job_seq = 100
        self.cancel_flag = False
        self.current_task: asyncio.Task[None] | None = None
        self.job: dict[str, Any] = self._idle_job()

    def _idle_job(self) -> dict[str, Any]:
        return {
            "status": 0,
            "job_id": self.job_seq,
            "operation": "",
            "state": "idle",
            "active": False,
            "cancellable": False,
            "cancel_requested": False,
            "title_id": "",
            "title_name": "",
            "source_type": "",
            "source": "",
            "runtime_source": "",
            "destination": "",
            "delete_source": False,
            "total_bytes": 0,
            "processed_bytes": 0,
            "total_files": 0,
            "processed_files": 0,
            "progress_percent": 0,
            "speed_bytes_per_second": 0,
            "elapsed_ms": 0,
            "affected_titles": [],
            "result_status": 0,
            "result_error": "",
            "result_error_reason": "",
            "scan_queued": False,
        }

    def start_install(self, source: str, source_type: str, destination: str) -> dict[str, Any]:
        if self.job.get("active"):
            raise HTTPException(status_code=409, detail="Mock PS5 已有正在进行的传输/安装任务")

        self.job_seq += 1
        self.cancel_flag = False
        name_part = Path(source).name
        m = TITLE_ID_RE.search(name_part)
        title_id = m.group(1).upper() if m else f"MOCK{self.job_seq:05d}"
        title_name = Path(name_part).stem
        total_bytes = 256 * 1024 * 1024

        self.job = {
            "status": 0,
            "job_id": self.job_seq,
            "operation": "install",
            "state": "transferring",
            "active": True,
            "cancellable": True,
            "cancel_requested": False,
            "title_id": title_id,
            "title_name": title_name,
            "source_type": source_type,
            "source": source,
            "runtime_source": source,
            "destination": destination or "/user/app",
            "delete_source": False,
            "total_bytes": total_bytes,
            "processed_bytes": 0,
            "total_files": 12,
            "processed_files": 0,
            "progress_percent": 0,
            "speed_bytes_per_second": 96 * 1024 * 1024,
            "elapsed_ms": 0,
            "affected_titles": [title_id],
            "result_status": 0,
            "result_error": "",
            "result_error_reason": "",
            "scan_queued": False,
        }
        self.current_task = asyncio.create_task(self._simulate_progress(title_id, title_name, source, source_type, destination, total_bytes))
        return dict(self.job)

    async def _simulate_progress(
        self,
        title_id: str,
        title_name: str,
        source: str,
        source_type: str,
        destination: str,
        total_bytes: int,
    ) -> None:
        started = time.time()
        steps = 8
        for step in range(1, steps + 1):
            await asyncio.sleep(0.35)
            if self.cancel_flag:
                self.job["state"] = "cancelled"
                self.job["active"] = False
                self.job["cancellable"] = False
                self.job["elapsed_ms"] = int((time.time() - started) * 1000)
                return
            pct = int(step * 100 / steps)
            self.job["progress_percent"] = min(pct, 99 if step < steps else 100)
            self.job["processed_bytes"] = int(total_bytes * step / steps)
            self.job["processed_files"] = int(12 * step / steps)
            self.job["elapsed_ms"] = int((time.time() - started) * 1000)
            self.job["state"] = "installing" if step == steps - 1 else "transferring"

        self.job["state"] = "completed"
        self.job["active"] = False
        self.job["cancellable"] = False
        self.job["scan_queued"] = True

        # 更新或追加到 Mock PS5 已安装游戏列表
        self.games = [g for g in self.games if g["title_id"] != title_id]
        now = int(time.time())
        self.games.insert(
            0,
            {
                "path": f"{destination.rstrip('/')}/{Path(source).name}" if destination else f"/user/app/{title_id}/app.pkg",
                "runtime_path": "" if source_type == "pkg" else f"{destination.rstrip('/')}/{Path(source).name}",
                "backport_path": "",
                "source_type": source_type,
                "image_type": "ufs" if source_type == "image" else "",
                "platform": "PS4" if title_id.startswith("CUSA") else "PS5",
                "title_id": title_id,
                "content_id": f"MOCK00-{title_id}_00-INSTALLED0000001",
                "title_name": title_name,
                "version": "01.000.000",
                "last_access_time": now,
                "install_time": now,
                "icon_url": "",
                "app_db_size_bytes": total_bytes,
                "installed": True,
                "managed": True,
                "mounted": source_type != "pkg",
                "image_backed": source_type == "image",
                "source_available": True,
                "installed_pkg": source_type == "pkg",
                "can_uninstall": True,
                "can_manage_source": source_type != "pkg",
                "can_toggle_fakelib": source_type != "pkg",
                "ignore_global_fakelib": False,
                "fakelib_mode": "auto",
                "fakelib_mode_override": False,
                "fakelib_default_mode": "auto",
                "fakelib_enabled": False,
                "fakelib_effective_enabled": False,
            },
        )


class PkgInstallReq(BaseModel):
    path: str


class SourceInstallReq(BaseModel):
    path: str
    destination_dir: str


class TitleReq(BaseModel):
    title_id: str


def build_mock_router() -> APIRouter:
    router = APIRouter(prefix="/mock-smp", tags=["mock-shadowmountplus"])
    state = MockShadowMountState()

    @router.post("/api/v1/version")
    async def mock_version() -> dict[str, Any]:
        return {
            "status": 0,
            "api_version": 1,
            "shadowmount_version": "1.7beta11-14.23.2 (MOCK)",
            "capabilities": [
                "web_ui",
                "storage_space",
                "list_games",
                "pkg_install",
                "smb2_smb3",
                "install_game_source",
                "storage_job_status",
                "storage_job_cancel",
                "mount_game",
                "unmount_game",
                "uninstall_game",
            ],
        }

    @router.post("/api/v1/games")
    async def mock_games() -> dict[str, Any]:
        return {
            "status": 0,
            "count": len(state.games),
            "size_included": True,
            "games": state.games,
        }

    @router.post("/api/v1/storage")
    async def mock_storage() -> dict[str, Any]:
        used = sum(g["app_db_size_bytes"] for g in state.games) + 120 * 1024**3
        total = 667 * 1024**3
        free = max(0, total - used)
        return {
            "status": 0,
            "count": 1,
            "destination_count": 2,
            "mounts": [
                {
                    "source": "/dev/ssd0",
                    "mount_point": "/data",
                    "filesystem": "ufs",
                    "total_bytes": total,
                    "free_bytes": free,
                    "available_bytes": free,
                    "used_bytes": used,
                    "read_only": False,
                }
            ],
            "destinations": [
                {"path": "/data/homebrew", "label": "内置 SSD (/data/homebrew)", "available_bytes": free},
                {"path": "/mnt/ext0/homebrew", "label": "M.2 扩展盘 (/mnt/ext0/homebrew)", "available_bytes": 950 * 1024**3},
            ],
        }

    @router.post("/api/v1/smb")
    async def mock_smb() -> dict[str, Any]:
        return {
            "status": 0,
            "dialect": 0x0311,
            "connections": [
                {
                    "name": "NAS",
                    "path": "smb://192.168.1.10/PS5",
                    "username": "nas",
                    "active": True,
                    "password_set": True,
                }
            ],
        }

    @router.post("/api/v1/packages/install", status_code=202)
    async def mock_pkg_install(req: PkgInstallReq) -> dict[str, Any]:
        return state.start_install(req.path, "pkg", "")

    @router.post("/api/v1/sources/install", status_code=202)
    async def mock_source_install(req: SourceInstallReq) -> dict[str, Any]:
        src_type = "image" if Path(req.path).suffix.lower() in (".ffpkg", ".ffpfsc", ".exfat", ".img") else "folder"
        return state.start_install(req.path, src_type, req.destination_dir)

    @router.post("/api/v1/games/storage/status")
    async def mock_job_status() -> dict[str, Any]:
        return dict(state.job)

    @router.post("/api/v1/games/storage/cancel")
    async def mock_job_cancel() -> dict[str, Any]:
        state.cancel_flag = True
        state.job["cancel_requested"] = True
        return dict(state.job)

    @router.post("/api/v1/games/uninstall")
    async def mock_uninstall(req: TitleReq) -> dict[str, Any]:
        before = len(state.games)
        state.games = [g for g in state.games if g["title_id"] != req.title_id]
        if len(state.games) == before:
            raise HTTPException(status_code=404, detail=f"未找到 {req.title_id}")
        return {
            "status": 0,
            "title_id": req.title_id,
            "uninstall_requested": True,
            "scan_queued": True,
            "scan_deferred": False,
            "scan_deferred_reason": "",
        }

    @router.post("/api/v1/games/mount")
    async def mock_mount(req: TitleReq) -> dict[str, Any]:
        for g in state.games:
            if g["title_id"] == req.title_id:
                g["mounted"] = True
                return {"status": 0, "title_id": req.title_id, "mounted": True}
        raise HTTPException(status_code=404, detail="Not found")

    @router.post("/api/v1/games/unmount")
    async def mock_unmount(req: TitleReq) -> dict[str, Any]:
        for g in state.games:
            if g["title_id"] == req.title_id:
                g["mounted"] = False
                return {"status": 0, "title_id": req.title_id, "mounted": False}
        raise HTTPException(status_code=404, detail="Not found")

    return router
