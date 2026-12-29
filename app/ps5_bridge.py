from __future__ import annotations

import socket
import time
from typing import Any

import httpx

from .config import Settings
from .db import VaultDB

UDP_PROBE_PACKET = b"SRCH * HTTP/1.1\r\ndevice-discovery-protocol-version:00030010\r\n"


def probe_ps5_udp(ip: str, timeout: float = 1.2) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ip": ip,
        "state": "offline",
        "status_line": "",
        "host_name": "",
        "system_version": "",
        "checked_at": time.time(),
    }
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(UDP_PROBE_PACKET, (ip, 9302))
        data, _ = sock.recvfrom(4096)
        text = data.decode("utf-8", errors="ignore")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines:
            result["status_line"] = lines[0]
            if "620" in lines[0]:
                result["state"] = "standby"
            elif "200" in lines[0]:
                result["state"] = "online"
            else:
                result["state"] = "responding"
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    k_low = k.strip().lower()
                    if k_low == "host-name":
                        result["host_name"] = v.strip()
                    elif k_low == "system-version":
                        result["system_version"] = v.strip()
    except OSError:
        pass
    finally:
        sock.close()
    return result


class PS5Bridge:
    def __init__(self, settings: Settings, db: VaultDB) -> None:
        self.settings = settings
        self.db = db

    def get_runtime_config(self) -> dict[str, Any]:
        cached = self.db.get_cache("runtime_config")
        cfg = {
            "ps5_mode": self.settings.ps5_mode,
            "ps5_ip": self.settings.ps5_ip,
            "ps5_port": self.settings.ps5_port,
            "smb_alias": self.settings.smb_alias,
            "ps5_default_dest": self.settings.ps5_default_dest,
            "enable_mock": self.settings.enable_mock,
        }
        if cached:
            saved = cached[0]
            for k in ("ps5_mode", "ps5_ip", "ps5_port", "smb_alias", "ps5_default_dest"):
                if k in saved and saved[k] not in (None, ""):
                    cfg[k] = saved[k]
        if cfg["ps5_mode"] == "mock" and not self.settings.enable_mock:
            cfg["ps5_mode"] = "real"
        return cfg

    def update_runtime_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        cfg = self.get_runtime_config()
        if "ps5_mode" in patch and patch["ps5_mode"] in ("mock", "real"):
            if patch["ps5_mode"] == "mock" and not self.settings.enable_mock:
                raise ValueError("Mock 模式未启用")
            cfg["ps5_mode"] = patch["ps5_mode"]
        if "ps5_ip" in patch and str(patch["ps5_ip"]).strip():
            cfg["ps5_ip"] = str(patch["ps5_ip"]).strip()
        if "ps5_port" in patch:
            cfg["ps5_port"] = int(patch["ps5_port"])
        if "smb_alias" in patch and str(patch["smb_alias"]).strip():
            cfg["smb_alias"] = str(patch["smb_alias"]).strip().rstrip("/")
        if "ps5_default_dest" in patch and str(patch["ps5_default_dest"]).strip():
            cfg["ps5_default_dest"] = str(patch["ps5_default_dest"]).strip()
        self.db.set_cache("runtime_config", cfg)
        return cfg

    def api_base(self) -> str:
        cfg = self.get_runtime_config()
        if cfg["ps5_mode"] == "mock" and self.settings.enable_mock:
            return f"http://127.0.0.1:{self.settings.app_port}/mock-smp"
        if self.settings.ps5_api_base:
            return self.settings.ps5_api_base.rstrip("/")
        return f"http://{cfg['ps5_ip']}:{cfg['ps5_port']}"

    async def _post(self, path: str, payload: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
        url = f"{self.api_base()}{path}"
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=payload if payload is not None else {})
            resp.raise_for_status()
            return resp.json()

    async def get_status_bundle(self) -> dict[str, Any]:
        cfg = self.get_runtime_config()
        udp = probe_ps5_udp(cfg["ps5_ip"])
        api_online = False
        version_info: dict[str, Any] = {}
        storage_info: dict[str, Any] = {}
        smb_info: dict[str, Any] = {}
        active_job: dict[str, Any] = {}
        api_error = ""

        try:
            version_info = await self._post("/api/v1/version", {}, timeout=2.5)
            api_online = True
            try:
                storage_info = await self._post("/api/v1/storage", {}, timeout=3.0)
            except Exception:
                pass
            try:
                smb_info = await self._post("/api/v1/smb", {"action": "list"}, timeout=3.0)
            except Exception:
                pass
            try:
                active_job = await self._post("/api/v1/games/storage/status", {}, timeout=2.5)
            except Exception:
                pass
        except Exception as exc:
            api_error = str(exc)

        return {
            "mode": cfg["ps5_mode"],
            "api_base": self.api_base(),
            "smb_alias": cfg["smb_alias"],
            "default_dest": cfg["ps5_default_dest"],
            "udp": udp,
            "api_online": api_online,
            "api_error": api_error,
            "version": version_info,
            "storage": storage_info,
            "smb": smb_info,
            "active_job": active_job,
        }

    async def get_ps5_games(self) -> dict[str, Any]:
        try:
            data = await self._post("/api/v1/games", {}, timeout=4.0)
            games = data.get("games", [])
            self.db.set_cache("ps5_games_snapshot", games)
            return {
                "live": True,
                "updated_at": time.time(),
                "games": games,
            }
        except Exception as exc:
            cached = self.db.get_cache("ps5_games_snapshot")
            if cached:
                return {
                    "live": False,
                    "updated_at": cached[1],
                    "games": cached[0],
                    "error": str(exc),
                }
            return {
                "live": False,
                "updated_at": 0,
                "games": [],
                "error": str(exc),
            }

    def build_smb_source_path(self, rel_path: str) -> str:
        cfg = self.get_runtime_config()
        alias = cfg["smb_alias"].rstrip("/")
        clean = rel_path.lstrip("/")
        return f"{alias}/{clean}"

    async def install_vault_item(self, item: dict[str, Any], destination_dir: str = "") -> dict[str, Any]:
        cfg = self.get_runtime_config()
        smb_path = self.build_smb_source_path(item["rel_path"])

        if item["item_type"] == "pkg":
            res = await self._post("/api/v1/packages/install", {"path": smb_path}, timeout=10.0)
            return {"endpoint": "/api/v1/packages/install", "source": smb_path, "response": res}

        dest = destination_dir.strip() or cfg["ps5_default_dest"]
        res = await self._post(
            "/api/v1/sources/install",
            {"path": smb_path, "destination_dir": dest},
            timeout=10.0,
        )
        return {
            "endpoint": "/api/v1/sources/install",
            "source": smb_path,
            "destination_dir": dest,
            "response": res,
        }

    async def enqueue_pkg_item(self, item: dict[str, Any]) -> dict[str, Any]:
        smb_path = self.build_smb_source_path(item["rel_path"])
        res = await self._post("/api/v1/packages/queue", {"action": "add", "path": smb_path}, timeout=10.0)
        return {"endpoint": "/api/v1/packages/queue", "source": smb_path, "response": res}

    async def cancel_storage_job(self) -> dict[str, Any]:
        return await self._post("/api/v1/games/storage/cancel", {}, timeout=5.0)

    async def uninstall_game(self, title_id: str) -> dict[str, Any]:
        return await self._post("/api/v1/games/uninstall", {"title_id": title_id}, timeout=8.0)

    async def mount_game(self, title_id: str, mount: bool) -> dict[str, Any]:
        ep = "/api/v1/games/mount" if mount else "/api/v1/games/unmount"
        return await self._post(ep, {"title_id": title_id}, timeout=8.0)
