from __future__ import annotations

import hashlib
import hmac
import secrets
import socket
import time
from collections import defaultdict
from pathlib import Path

from fastapi import Request

SESSION_COOKIE = "ps5_vault_session"
SESSION_TTL = 7 * 24 * 3600

LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>登录 — PS5 Vault 画报馆</title>
  <style>
    :root { --paper:#f6f4ef; --card:#ffffff; --ink:#18181b; --dim:#64615b; --cobalt:#0057d9; }
    * { box-sizing:border-box; }
    body {
      margin:0; min-height:100vh; display:grid; place-items:center; padding:20px;
      font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Microsoft YaHei",sans-serif;
      background:
        radial-gradient(60% 50% at 18% 8%, rgba(0,87,217,.07), transparent 65%),
        radial-gradient(50% 45% at 85% 90%, rgba(214,69,58,.055), transparent 65%),
        var(--paper);
      color:var(--ink);
    }
    .card {
      width:100%; max-width:410px; padding:38px 34px; border-radius:24px;
      background:var(--card); border:1px solid rgba(24,22,18,.09);
      box-shadow:0 22px 54px rgba(24,22,18,.1);
    }
    .seal {
      display:inline-flex; align-items:center; gap:9px; margin-bottom:20px;
      font-size:11px; font-weight:700; letter-spacing:1.6px; color:var(--cobalt);
    }
    .seal-box {
      width:32px; height:32px; border-radius:9px; background:var(--ink); color:#fbfaf7;
      font-family:"Songti SC","Noto Serif SC",Georgia,serif; font-weight:800; font-size:12px;
      display:grid; place-items:center;
    }
    h1 {
      margin:0 0 8px; font-family:"Songti SC","Noto Serif SC",Georgia,serif;
      font-size:26px; font-weight:800; letter-spacing:-.2px;
    }
    p { margin:0 0 24px; color:var(--dim); font-size:13.5px; line-height:1.65; }
    input {
      width:100%; padding:13px 15px; border-radius:12px;
      border:1px solid rgba(24,22,18,.16); background:#fbfaf7;
      color:var(--ink); font-size:15px; outline:none; transition:.2s;
    }
    input:focus { border-color:var(--cobalt); background:#fff; box-shadow:0 0 0 3px rgba(0,87,217,.12); }
    button {
      width:100%; margin-top:16px; padding:13px; border:none; border-radius:999px;
      background:var(--ink); color:#fff; font-size:14.5px; font-weight:600;
      cursor:pointer; transition:.2s; box-shadow:0 8px 22px rgba(24,22,18,.18);
    }
    button:hover { background:#2c2c31; transform:translateY(-1px); }
    button:disabled { opacity:.55; transform:none; cursor:not-allowed; }
    .err { margin-top:14px; color:#d6453a; font-size:13px; min-height:18px; text-align:center; }
  </style>
</head>
<body>
  <form class="card" id="loginForm">
    <div class="seal"><span class="seal-box">PS5</span>EDITORIAL GAME LOOKBOOK</div>
    <h1>欢迎翻阅 PS5 Vault</h1>
    <p>公网访问已开启加密保护。输入访问密码进入画报库，登录态保持 7 天。</p>
    <input id="pwd" type="password" placeholder="输入访问密码..." autocomplete="current-password" required autofocus />
    <button id="btn" type="submit">进入画报中控台</button>
    <div class="err" id="err"></div>
  </form>
  <script>
    document.getElementById('loginForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = document.getElementById('btn');
      const err = document.getElementById('err');
      const pwd = document.getElementById('pwd').value;
      btn.disabled = true; err.textContent = '';
      try {
        const res = await fetch('/api/auth/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password: pwd }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || '密码错误');
        window.location.href = '/';
      } catch (ex) {
        err.textContent = ex.message;
        btn.disabled = false;
      }
    });
  </script>
</body>
</html>
"""


class AuthManager:
    def __init__(
        self,
        password: str,
        state_dir: Path,
        public_host: str = "",
        trust_lan_bypass: bool = True,
        frpc_host: str = "",
    ) -> None:
        self.password = password
        self.public_host = public_host.lower().strip()
        self.trust_lan_bypass = trust_lan_bypass
        self.frpc_host = frpc_host.strip()
        self._secret = self._load_or_create_secret(state_dir / "auth_secret")
        self._frpc_ip_cache: tuple[str, float] = ("", 0.0)
        self._failures: dict[str, list[float]] = defaultdict(list)

    @staticmethod
    def _load_or_create_secret(path: Path) -> bytes:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            if len(raw) >= 32:
                return raw.encode("utf-8")
        token = secrets.token_hex(32)
        path.write_text(token, encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return token.encode("utf-8")

    @property
    def enabled(self) -> bool:
        return bool(self.password)

    def _resolve_frpc_ip(self) -> str:
        now = time.time()
        ip, ts = self._frpc_ip_cache
        if now - ts < 30.0:
            return ip
        resolved = ""
        if self.frpc_host:
            try:
                resolved = socket.gethostbyname(self.frpc_host)
            except OSError:
                resolved = ""
        self._frpc_ip_cache = (resolved, now)
        return resolved

    def is_public_request(self, request: Request) -> bool:
        if not self.trust_lan_bypass:
            return True
        if request.headers.get("x-ps5-public") == "1":
            return True
        if request.headers.get("x-forwarded-host") or request.headers.get("x-forwarded-proto"):
            return True
        host = (request.headers.get("host") or "").split(":", 1)[0].lower()
        if host and self.public_host and host == self.public_host:
            return True
        client_ip = request.client.host if request.client else ""
        frpc_ip = self._resolve_frpc_ip()
        if frpc_ip and client_ip == frpc_ip:
            return True
        return False

    def client_key(self, request: Request) -> str:
        xff = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if xff:
            return xff
        return request.client.host if request.client else "unknown"

    def check_rate_limit(self, key: str) -> bool:
        now = time.time()
        recent = [t for t in self._failures[key] if now - t < 300]
        self._failures[key] = recent
        return len(recent) < 10

    def record_failure(self, key: str) -> None:
        self._failures[key].append(time.time())

    def clear_failures(self, key: str) -> None:
        self._failures.pop(key, None)

    def verify_password(self, candidate: str) -> bool:
        if not self.password:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self.password.encode("utf-8"))

    def mint_cookie(self) -> str:
        exp = int(time.time()) + SESSION_TTL
        sig = hmac.new(self._secret, str(exp).encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def verify_cookie(self, token: str | None) -> bool:
        if not token or "." not in token:
            return False
        exp_s, sig = token.split(".", 1)
        try:
            exp = int(exp_s)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        expected = hmac.new(self._secret, exp_s.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def is_authenticated(self, request: Request) -> bool:
        if not self.enabled:
            return True
        if not self.is_public_request(request):
            return True
        return self.verify_cookie(request.cookies.get(SESSION_COOKIE))
