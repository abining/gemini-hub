# Gemini Hub

自托管多账号 Gemini APP 网关与中文 Web 对话管理服务，基于 Python 3.13、FastAPI 与 [Nativu5/Gemini-FastAPI](https://github.com/Nativu5/Gemini-FastAPI)（MIT）上游适配器，结合 `gemini-webapi==2.1.1`（AGPL-3.0）提供多账号调度、故障冷却、会话亲和、加密凭据存储与 OpenAI 兼容接口。

> **当前交付状态与未验证边界**
> - 已完成 `linux/amd64` 镜像构建、隔离容器功能验证及 HTTPS 部署检查；持续集成执行功能测试、容器检查和镜像制品导出。
> - **未经真实账号验证**：目前未使用任何真实 Google/Gemini Cookie 进行线上对话或长周期续期测试，真实网络下的模型返回与 Cookie 续期行为标记为未验证。
> - 仅支持导入用户本人显式授权的 Gemini 网页会话 Cookie，**禁止**任何自动提取浏览器 Cookie、绕过验证码或规避配额的行为。

---

## 核心特性与安全边界

- **多账号池调度与隔离**：支持加权负载均衡、单账号并发上限、分类冷却退避、首块前有界故障转移（流中不切换账号）以及严格对话亲和（不跨账号共享 `metadata`）。
- **凭据安全与最小权限**：
  - 账号 Cookie 使用部署主密钥（`HUB_MASTER_KEY_FILE=/app/secrets/master.key`）通过 HKDF-SHA256 + AES-256-GCM 加密后写入 SQLite，主密钥与数据库持久化目录分离存放。
  - 管理员登录采用 `scrypt` 密码哈希、`HttpOnly` 会话 Cookie、CSRF 校验与按 IP 限速；日志与错误响应自动脱敏，不回显 Cookie、Bearer Token 与 API Key。
  - OpenAI 兼容接口（`/v1/models`、`/v1/chat/completions`）强制使用可吊销的 Bearer API Key（`ghub_...`）鉴权。
  - 可选安装 `extension/` Chrome/Edge MV3 扩展：仅在显式点击时读取当前 `https://gemini.google.com` 活动标签页所属存储区的 `__Secure-1PSID` 与可选 `__Secure-1PSIDTS`，通过管理后台签发的 5 分钟单次配对令牌上传至 `/api/extension/import`（新导入账号默认禁用，需探测后手动启用）。
- **空账号池安全降级**：
  - 无可用账号时可正常启动后台与管理端：`GET /health` 返回 `200`（`ready: false`），`GET /ready` 返回 `503`（`reason: "no_enabled_accounts"`）。
  - 绝不回退为 guest 访客模式，也不伪造模型响应。
- **能力边界**（见 `GET /api/info`）：支持流式输出（`streaming: true`）；当前版本不支持文件/图片附件（`attachments: false`）与图片生成（`image_generation: false`）。

---

## 目录结构

| 路径 | 用途 |
|---|---|
| `app/` | 采纳自 `Nativu5/Gemini-FastAPI` 的上游协议适配、LMDB 存储与数据模型（含 `app/LICENSE`） |
| `hub/` | Gemini Hub 管理层、安全鉴权、加密存储、调度器与 API 路由 |
| `web/` | 中文对话与管理前端（静态模块与本地审查后的渲染库） |
| `extension/` | Chrome/Edge MV3 浏览器扩展（显式点击配对导入当前 Gemini 标签页会话；含中文安装说明与归属声明） |
| `tests/` | `tests/upstream/`（上游回归测试）、`tests/hub/`（Hub 功能与安全测试）与 `tests/web/`（前端与扩展测试） |
| `Dockerfile` / `compose.yaml` | Python 3.13 `linux/amd64` 非 root 容器构建与本地回环受限编排 |
| `.github/workflows/image.yml` | CI 功能测试、`linux/amd64` 镜像构建、容器冒烟与制品归档（不推送 registry） |
| `scripts/` | 生产目录与密钥初始化、备份恢复、制品校验、升级与回滚脚本 |
| `docs/` | 中文部署文档（[docs/deployment.md](docs/deployment.md)）与运维手册（[docs/operations.md](docs/operations.md)） |

---

## 本地开发与测试

项目使用 `uv` 与 `uv.lock` 锁定 Python 3.13 依赖：

```bash
# 安装锁定依赖（含测试分组）
uv sync --locked --all-groups

# 运行全部功能与回归测试
uv run pytest -q

# 运行部署与运维脚本回归测试（含 mock docker、合成 DB 与归档校验）
uv run pytest scripts/tests -v
```

开发模式本地空池启动（默认监听 `127.0.0.1:18620`）：

```bash
uv run python -m hub
```

---

## 生产部署与运维文档

- 默认部署目录：`/opt/gemini-hub`
- 默认本机监听：`127.0.0.1:18620`（仅回环，无新增公网入站端口）
- 示例公网域名：`https://gemini.example.com`（替换为自己的域名，经 Cloudflare Tunnel 转发）

请先阅读以下中文操作文档：
1. [部署与 Cloudflare Tunnel 配置指南](docs/deployment.md)
2. [日常运维、备份恢复与升级回滚手册](docs/operations.md)

---

## 开源许可与第三方声明

本项目整体采用 **GNU AGPL-3.0** 许可发布（见 [LICENSE](LICENSE)），并保留上游 MIT 组件版权与依赖清单（见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。

### 参考与复用项目

| 项目 | 本项目中的用途 |
|---|---|
| [Nativu5/Gemini-FastAPI](https://github.com/Nativu5/Gemini-FastAPI) | 直接复用后端适配器、模型、LMDB 会话存储和上游回归测试，基于固定提交扩展管理层 |
| [HanaokaYuzu/Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) | 使用固定版本 `gemini-webapi==2.1.1` 作为 Gemini APP 连接依赖 |
| [zhiyu1998/Gemi2Api-Server](https://github.com/zhiyu1998/Gemi2Api-Server) | 参考多账号冷却、退避与故障降级设计，未直接复制其实现 |
| [markedjs/marked](https://github.com/markedjs/marked) | 前端 Markdown 解析，固定版本本地分发 |
| [cure53/DOMPurify](https://github.com/cure53/DOMPurify) | 清理 Markdown 生成的 HTML，固定版本本地分发 |
| [czg86389-hub/muse2api](https://github.com/czg86389-hub/muse2api) | 参考 `extension/`（MIT）显式点击导入交互与活动标签页 Cookie 存储区匹配模式，改写为 Gemini 会话白名单与短时配对令牌流程 |

复用范围、固定版本、上游版权与许可证见第三方声明。本项目新增 `hub/` 管理层与中文前端，不代表 Google 官方产品。

### 对应源码获取与本机构建镜像加速

- **对应源码提供（AGPL-3.0 第 13 条）**：容器构建阶段会通过 [`scripts/package-source.py`](scripts/package-source.py) 按固定白名单（仅含 `app/`、`hub/`、`web/`、`extension/`、构建与运维脚本、`pyproject.toml`、`uv.lock`、`Dockerfile`、`compose.yaml`、`.env.example` 与许可声明，严格排除 `.env`、`secrets/`、`data/`、`work/`、`outputs/` 与缓存）生成 `/app/source/gemini-hub-source.tar.gz`；运行中服务在登录页与主界面提供 `GET /source` 下载链接（本地未打包时返回 `404`）。管理后台另提供 `GET /api/admin/extension/download` 导出严格白名单的浏览器扩展压缩包（也可使用 [`scripts/package-extension.py`](scripts/package-extension.py) 离线打包）。
- **可选 Debian Apt 镜像构建参数**：`Dockerfile` 默认保留官方 Debian 源；若本机网络环境需加速 `apt`，可在构建时传入 `--build-arg DEBIAN_MIRROR=mirrors.tuna.tsinghua.edu.cn`（仅替换镜像域名，不关闭 TLS 或 GPG 签名校验）。
