from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_root: Path
    state_dir: Path
    inbox_dir: Path
    downloading_dir: Path
    pkg_dir: Path
    games_dir: Path
    backports_dir: Path
    icons_dir: Path
    covers_dir: Path
    baidupcs_config_dir: Path
    db_path: Path

    ps5_ip: str
    ps5_port: int
    ps5_firmware: str
    ps5_mode: str  # "mock" or "real"
    ps5_api_base: str
    enable_mock: bool
    smb_alias: str
    ps5_default_dest: str

    delete_archive_after_extract: bool
    inbox_poll_interval: int
    inbox_stable_seconds: int
    app_port: int

    auth_password: str
    public_host: str
    trust_lan_bypass: bool
    frpc_host: str

    rawg_api_key: str
    rawg_proxy: str
    rawg_sync_interval_hours: int
    translate_api_key: str
    translate_base_url: str
    translate_model: str

    baidupcs_bin: str
    baidu_default_remote_dir: str

    @property
    def effective_ps5_api_base(self) -> str:
        if self.ps5_mode == "mock" and self.enable_mock:
            return f"http://127.0.0.1:{self.app_port}/mock-smp"
        if self.ps5_api_base:
            return self.ps5_api_base.rstrip("/")
        return f"http://{self.ps5_ip}:{self.ps5_port}"


def load_settings() -> Settings:
    data_root = Path(os.getenv("PS5_DATA_ROOT", "/data/ps5")).resolve()
    state_dir = Path(os.getenv("PS5_STATE_DIR", "/app/state")).resolve()
    app_port = int(os.getenv("APP_PORT", "18550"))
    ps5_ip = os.getenv("PS5_IP", "192.168.1.100").strip()
    ps5_port = int(os.getenv("PS5_API_PORT", "10101"))
    ps5_firmware = os.getenv("PS5_FIRMWARE", "14.40").strip() or "14.40"
    ps5_mode = os.getenv("PS5_MODE", "mock").strip().lower()
    if ps5_mode not in ("mock", "real"):
        ps5_mode = "real"
    enable_mock = os.getenv("ENABLE_MOCK", "1").strip().lower() in ("1", "true", "yes", "on")
    ps5_api_base = os.getenv("PS5_API_BASE", "").strip()
    smb_alias = os.getenv("SMB_ALIAS", "smb://NAS").strip().rstrip("/")
    ps5_default_dest = os.getenv("PS5_DEFAULT_DEST", "/data/homebrew").strip()
    delete_after = os.getenv("DELETE_ARCHIVE_AFTER_EXTRACT", "1").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    s = Settings(
        data_root=data_root,
        state_dir=state_dir,
        inbox_dir=data_root / "inbox",
        downloading_dir=data_root / "inbox" / ".downloading",
        pkg_dir=data_root / "pkg",
        games_dir=data_root / "games",
        backports_dir=data_root / "backports",
        icons_dir=state_dir / "icons",
        covers_dir=state_dir / "covers",
        baidupcs_config_dir=state_dir / "baidupcs",
        db_path=state_dir / "vault.db",
        ps5_ip=ps5_ip,
        ps5_port=ps5_port,
        ps5_firmware=ps5_firmware,
        ps5_mode=ps5_mode,
        ps5_api_base=ps5_api_base,
        enable_mock=enable_mock,
        smb_alias=smb_alias,
        ps5_default_dest=ps5_default_dest,
        delete_archive_after_extract=delete_after,
        inbox_poll_interval=max(2, int(os.getenv("INBOX_POLL_INTERVAL", "4"))),
        inbox_stable_seconds=max(1, int(os.getenv("INBOX_STABLE_SECONDS", "3"))),
        app_port=app_port,
        auth_password=os.getenv("AUTH_PASSWORD", "").strip(),
        public_host=os.getenv("PUBLIC_HOST", "").strip(),
        trust_lan_bypass=os.getenv("TRUST_LAN_BYPASS", "1").strip().lower() in ("1", "true", "yes", "on"),
        frpc_host=os.getenv("FRPC_HOST", "").strip(),
        rawg_api_key=os.getenv("RAWG_API_KEY", "").strip(),
        rawg_proxy=os.getenv("RAWG_PROXY", "").strip(),
        rawg_sync_interval_hours=max(6, int(os.getenv("RAWG_SYNC_INTERVAL_HOURS", "168"))),
        translate_api_key=(os.getenv("TRANSLATE_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or "").strip(),
        translate_base_url=(os.getenv("TRANSLATE_BASE_URL") or os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com/v1").strip().rstrip("/"),
        translate_model=os.getenv("TRANSLATE_MODEL", "deepseek-chat").strip(),
        baidupcs_bin=os.getenv("BAIDUPCS_BIN", "/usr/local/bin/BaiduPCS-Go").strip(),
        baidu_default_remote_dir=os.getenv("BAIDU_REMOTE_DIR", "/ps5").strip() or "/ps5",
    )
    for d in (
        s.state_dir,
        s.icons_dir,
        s.covers_dir,
        s.baidupcs_config_dir,
        s.inbox_dir,
        s.downloading_dir,
        s.pkg_dir,
        s.games_dir,
        s.backports_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)
    return s


settings = load_settings()
