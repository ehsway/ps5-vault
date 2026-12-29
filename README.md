<div align="center">

# PS5 Vault

**面向自托管 NAS 的 PS5 游戏画报冷库 · 网盘 16KB 零下载 AI 排雷体检 · ShadowMountPlus 局域网推装中控**

[![License: MIT](https://img.shields.io/badge/License-MIT-0057d9.svg?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/Docker-AMD64%20%7C%20ARM64-2496ED?style=flat-square&logo=docker&logoColor=white)](Dockerfile)
[![ShadowMountPlus](https://img.shields.io/badge/ShadowMountPlus-SMB%20流式安装-181612?style=flat-square)](https://github.com/drakmor/shadowMountPlus)

[界面预览](#-界面预览) · [核心特性](#-核心特性) · [架构流程](#-工作流与架构) · [快速部署](#-快速开始docker-compose) · [环境变量](#-环境变量说明) · [真机对接](#-配合-shadowmountplus-使用)

</div>

---

> **PS5 Vault** 是一套专为自托管 NAS（飞牛 fnOS / 群晖 / 威联通 / Unraid / Docker）打造的 PS5 游戏冷库管理与传输中控面板。
>
> 它打通了 **「游戏画报检索 → 网盘 16KB 零下载 AI 体检排雷 → 断点续传与全自动解压归档 → 按游戏聚合一键推装到 PS5」** 的完整闭环，让你彻底告别在网盘大杂烩里误下上百 GB PC 版、反复手动解压分卷、以及在十几个零散 DLC 文件里逐个点安装的繁琐体验。

---

## 📸 界面预览

### 1. 探索画报（暖白杂志风图鉴 · 模糊联想搜索 · 心愿单）
![探索画报](docs/screenshots/catalog.png)

### 2. 我的游戏（按 Title ID 聚合 · 同目录多 DLC 合并单项目推装）
![我的游戏冷库](docs/screenshots/library.png)

### 3. 传输中心（16KB 零下载远程透视 · AI 整包排雷 · 互斥双方案推荐）
![百度网盘智能体检](docs/screenshots/inspect.png)

---

## ✨ 核心特性

### 🔍 16KB 零下载远程透视 + AI 整包排雷体检
面对网盘里动辄几百 GB、混杂着 PC 移植版 / 模拟器 / 低固件降级包 / 加密分卷 / 多套互斥本体的共享文件夹，点击 **「✦ 智能体检」** 即可在数秒内完成深度验货：
- **零落盘二进制透视**：仅通过 HTTP `Range` 读取每个代表文件前 **16 KB**（ZIP/7Z 顺带读尾 64 KB），无需下载全包即可：
  - 校验真实 PKG 魔数：**`\x7fFIH`**（真 PS5 本体）、**`\x7fLIH`**（真 PS5 增量补丁）、**`\x7fCNT`**（真 PS4 PKG），连改后缀伪装的文件也能识破；
  - 透视 **RAR5 / RAR4 / ZIP / 7Z** 压缩包内部真实文件名，并**提前检测是否设有解压密码**；
  - 自动折叠 `part01 ~ partN` 分卷并做**缺卷完整性校验**，缺卷直接红牌拦截。
- **结合你主机固件的 AI 整包裁决**：接入任意 OpenAI 兼容大模型（DeepSeek / OpenAI / OneAPI 等），结合你配置的 `PS5_FIRMWARE`（如 `14.40` / `9.60` / `4.03`）：
  - 自动排除 PC 电脑版、Windows 模拟器、群二维码、广告文档、不兼容旧固件工具与多余降级补丁（`backport`）；
  - 遇到两套互斥本体时自动拆分 **「方案 A（推荐）/ 方案 B（备选）」**，自动剔除重复 DLC 子集，点一下直接按推荐方案合并下载；
  - 体检结果按目录指纹缓存在本地 SQLite，目录未变动时 0 秒秒出。

### 🎮 按游戏聚合冷库 + 多 DLC 合并单项目安装
- **1 款游戏 = 1 张主卡**：后端按 `Title ID`（及同源子目录）自动将同一款游戏的 **本体 + 升级补丁 + 全部 DLC** 聚合为 1 张游戏卡，点击 **「⚡ 一键全套安装」** 自动严格按 **本体 → 补丁 → DLC 合集** 顺序推送给 `ShadowMountPlus` 队列。
- **多 DLC 自动合并**：无论是在网盘体检阶段、Inbox 解压归档阶段，还是在冷库卡片明细中，同一文件夹内的多个 DLC `.pkg` 均自动合并为 **1 个 DLC 合集项目**，一键批量入队安装，不再被十几个碎文件刷屏。
- **离线待装队列**：PS5 未开机时点击安装自动暂存进待装队列，开机后一键推送。

### ⚡ 高速下载、断点续传与 Inbox 全自动归档
- **全局总进度与断点续传**：内置 `BaiduPCS-Go`，拉取多卷压缩包或组合方案前自动递归统计总字节数，统一展示全局百分比、实时速度与总剩余时间；支持手动停止后保留断点、**容器重启僵尸任务自愈**以及一键 **「▶ 续传」**。
- **Inbox 零人工解压整理**：内置官方静态完整版 7-Zip（支持 RAR5 多卷与文件夹内嵌分卷），下载落盘或手动拖入 `inbox/` 后自动检测文件稳定 → 0.1 秒预检跳过非游戏工具包 → 带实时进度条自动解压 → 校验落盘后自动清理原压缩包。
- **自动识名与配封面**：解析 `.pkg` 头部与 `sce_sys/param.json` / `param.sfo`，自动反查官方 Title ID 数据库识别中文名、规整文件名并匹配高清海报，也支持卡片内手动改名与上传/外链换封面。

### 🎨 暖白杂志画报风 UI & 1,500+ 动态中文图鉴
- 摒弃压抑的黑底后台模板，采用温润象牙纸感底色 + 纯白留白画框卡片，桌面端顶部悬浮胶囊导航 + 手机端底部 Dock 全适配。
- 预置精选热门主机大作，可选接入 **RAWG API** 扩充 1,500+ PS5/PS4 动态图鉴并后台全量中文化；支持英文缩写、罗马数字、玩家常用中文昵称（如 `老头环 / 大表哥2 / 血源`）模糊检索与实时富媒体联想下拉。
- **双态安全访问**：可选开启密码保护（`AUTH_PASSWORD`）——局域网访问免密直连，公网反代域名访问自动触发登录拦截（7 天 HttpOnly Cookie + 登录限流）。

---

## 🧭 工作流与架构

```mermaid
flowchart LR
    A["百度网盘 /ps5 或分享链接"] --> B["16KB 远程透视 + AI 整包体检"]
    B -->|"剔除 PC 版 / 降级包 / 残卷<br/>输出方案 A/B"| C["SVIP 合并下载 & 断点续传"]
    L["手动拖入 NAS inbox/"] --> D
    C --> D["Inbox 自动预检 & 7-Zip 解压"]
    D -->|"本体 / 补丁 / 多 DLC 子目录归档<br/>Title ID 识名配封面"| E["NAS 聚合游戏冷库"]
    E -->|"一键按序推装<br/>本体 → 补丁 → DLC 合集"| F["PS5 ShadowMountPlus (10101)<br/>SMB 千兆局域网流式安装"]
```

### 技术栈
- **后端**：Python 3 · FastAPI · Uvicorn · SQLite (WAL) · httpx
- **前端**：零构建原生 HTML5 / CSS3 / Vanilla JS（单文件无框架依赖，改即生效）
- **工具链**：`BaiduPCS-Go` · `7-Zip (7zzs)` · Docker (支持 `linux/amd64` & `linux/arm64`)

---

## 🚀 快速开始（Docker Compose）

### 第 1 步：克隆仓库并准备配置文件
```bash
git clone https://github.com/ehsway/ps5-vault.git
cd ps5-vault
cp .env.example .env
```

按需编辑 `.env`（首次上手可先保持默认的 `PS5_MODE=mock`，**无需连接 PS5 即可 1 分钟启动体验完整界面与模拟安装**）：
- 填入 `PS5_IP`、`PS5_FIRMWARE`（例如 `14.40`）并将 `PS5_MODE=real` 即可切至真机模式；
- 填入 `TRANSLATE_API_KEY`（任意 OpenAI 兼容接口，如 DeepSeek）即可启用 **AI 整包体检**与图鉴中文化；
- 填入 `RAWG_API_KEY` 可扩充 1,500+ PS5/PS4 全平台图鉴与高清封面。

### 第 2 步：修改 NAS 游戏目录挂载
打开 `docker-compose.yml`，将左侧 `./data/ps5` 替换为你 NAS 上存放 PS5 游戏的真实宿主机路径（例如飞牛 NAS `/vol1/1000/PS5` 或群晖 `/volume1/PS5`）：
```yaml
volumes:
  - /你的NAS路径/PS5:/data/ps5
  - ./state:/app/state
```

### 第 3 步：一键构建并启动
```bash
docker compose up -d --build
```

启动完成后，浏览器打开 **`http://<你的NAS内网IP>:18550`** 即可使用！

> **提示**：国内网络环境构建镜像时若从 GitHub 拉取 `BaiduPCS-Go` / `7-Zip` 较慢，可在 `docker-compose.yml` 中取消 `GITHUB_MIRROR` 注释后重新构建。

---

## ⚙️ 环境变量说明

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `APP_PORT` | `18550` | Web 控制台监听端口 |
| `PS5_MODE` | `mock` | `mock` 演示联调模式 / `real` 对接局域网 PS5 真机 |
| `PS5_IP` | `192.168.1.100` | PS5 局域网固定 IP（也可启动后在网页右上角「连接设置」随时修改） |
| `PS5_API_PORT` | `10101` | PS5 上 `ShadowMountPlus` 的 HTTP API 端口 |
| `PS5_FIRMWARE` | `14.40` | 你的 PS5 当前固件版本，供 AI 整包体检判断降级补丁与插件兼容性 |
| `SMB_ALIAS` | `smb://NAS` | 在 ShadowMountPlus 中配置好的 NAS SMB 共享别名 |
| `PS5_DEFAULT_DEST` | `/data/homebrew` | 散装游戏目录传输到 PS5 时的默认目标路径 |
| `DELETE_ARCHIVE_AFTER_EXTRACT` | `1` | Inbox 解压并校验落盘成功后是否自动删除原压缩包（`1` 删除 / `0` 保留） |
| `BAIDU_REMOTE_DIR` | `/ps5` | 百度网盘默认浏览与转存目录 |
| `AUTH_PASSWORD` | *(空)* | 公网访问登录密码；留空不拦截，设置后默认局域网免密、公网强制密码登录 |
| `PUBLIC_HOST` | *(空)* | 公网反代域名（如 `ps5.example.com`），用于识别公网访问触发登录拦截 |
| `TRUST_LAN_BYPASS` | `1` | `1` 表示局域网直连免密，仅公网域名/反代请求需要输入密码 |
| `RAWG_API_KEY` | *(空)* | RAWG 免费 API Key，用于同步新游图鉴与自动抓取高清封面 |
| `RAWG_PROXY` | *(空)* | 仅 RAWG 与封面抓取使用的代理（如 `http://192.168.1.2:7890`）；百度网盘与 PS5 始终直连 |
| `TRANSLATE_API_KEY` | *(空)* | OpenAI 兼容大模型 API Key（用于 AI 整包体检与图鉴中文化） |
| `TRANSLATE_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容接口地址 |
| `TRANSLATE_MODEL` | `deepseek-chat` | 使用的模型名称 |

---

## 🔌 配合 ShadowMountPlus 使用

1. **NAS 目录约定**：启动容器后，挂载目录 `/data/ps5` 下会自动创建以下子目录：
   ```text
   PS5/
   ├── inbox/        # 投递区：网盘下载完成或手动拖入压缩包/PKG，自动预检解压归档
   ├── pkg/          # 冷库 PKG 区：已规整的本体、补丁，以及按子目录存放的多 DLC 合集
   ├── games/        # 冷库散装/镜像区：含 sce_sys 的游戏目录或 .ffpkg / .exfat 等镜像
   └── backports/    # 降级补丁暂存区
   ```
2. **开启 NAS SMB 共享**：将上述 `PS5/` 目录通过 SMB 发布到局域网（如 `\\192.168.1.10\PS5`）。
3. **配置 ShadowMountPlus**：
   - PS5 运行自制环境并拉起 `ShadowMountPlus`（默认端口 `10101`）；
   - 打开 `http://<PS5_IP>:10101` → **Settings → SMB**，添加你的 NAS 共享并命名为 `NAS`（与 `SMB_ALIAS=smb://NAS` 一致），点击测试连通；
   - 回到 **PS5 Vault** 右上角齿轮图标，将模式切为 **真机模式** 并填好 PS5 IP，即可直接一键推装！

---

## 🛠️ 本地开发与调试

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

PS5_MODE=mock PS5_DATA_ROOT=./dev_data PS5_STATE_DIR=./dev_state \
  uvicorn app.main:app --reload --host 0.0.0.0 --port 18550
```

核心接口速览：
- `GET /api/overview`：NAS 磁盘、PS5 在线状态、聚合冷库 `vault_groups`、下载与解压队列总览
- `GET /api/catalog` / `GET /api/catalog/suggest`：分页游戏图鉴与模糊联想搜索
- `POST /api/baidu/inspect`：触发网盘目录 16KB 零下载远程透视 + AI 整包体检
- `POST /api/baidu/download` / `POST /api/baidu/resume/{job_id}` / `POST /api/baidu/cancel`：多选合并下载、断点续传与强力停止
- `POST /api/vault/group/install`：按「本体 → 补丁 → DLC 合集」严格顺序推装到 PS5

---

## 🙏 致谢

- [ShadowMountPlus](https://github.com/drakmor/shadowMountPlus) — 强大的 PS5 游戏挂载与 SMB 流式安装后端
- [BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go) — 高性能命令行百度网盘客户端
- [7-Zip](https://github.com/ip7z/7zip) — 完整的 RAR5 / 7Z / ZIP 解压引擎
- [RAWG API](https://rawg.io/) & [PROSPEROPatches](https://prosperopatches.com/) — 游戏元数据与公开 Title ID 参考

---

## ⚠️ 免责声明

本项目（**PS5 Vault**）是一个开源的自托管媒体库管理与局域网文件传输工具，**仅用于管理用户合法拥有的主机游戏个人备份、元数据索引与局域网设备间传输**。

- 本项目**不提供、不托管、不索引、也不链接**任何受版权保护的游戏文件、固件或破解程序；
- 请在遵守所在地法律法规与软件许可协议的前提下使用本工具，使用者需自行承担由此产生的一切责任。

---

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。
