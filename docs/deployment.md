# Gemini Hub 中文部署指南

本文档面向目标生产服务器（默认部署目录 `/opt/gemini-hub`，默认公网域名 `https://gemini.example.com`），采用 **GitHub Actions 构建 `linux/amd64` 镜像产物 -> 本机校验中转 -> 服务器离线 `docker load` 启动** 的交付模式。

> **重要声明与前提**
> 1. **未经真实账号验证**：当前尚未导入真实 Google/Gemini Cookie 完成线上对话验证，部署完成空池健康验证后，仍需由管理员手动导入已授权账号并做真实账号测试。
> 2. **保留已有服务**：所有步骤与脚本仅操作 `gemini-hub`（容器名与 Compose 项目名均为 `gemini-hub`，端口 `127.0.0.1:18620`），绝不停止、修改或删除服务器上其他应用的容器、卷或路由。
> 3. **禁止在服务器编译**：服务器不拉取源码、不运行 `docker build` 或前端构建，只接收验证通过的镜像归档、`compose.yaml` 与运维脚本。
> 4. **禁止自动提取 Cookie**：不要在任何脚本或服务器上安装/运行自动读取浏览器本地 Cookie 的工具。

---

## 1. 架构与端口规划

| 项目 | 生产默认值 | 说明 |
|---|---|---|
| 部署目录 | `/opt/gemini-hub` | 与其他项目完全隔离 |
| Compose 项目 / 容器名 | `gemini-hub` | 防止与 `已有应用` 冲突 |
| 本机绑定地址 | `127.0.0.1:18620` | 仅监听本机回环，不暴露 `0.0.0.0` |
| 对外公网域名 | `https://gemini.example.com` | 复用既有 `cloudflared` 隧道新增主机名路由 |
| 运行用户 | `10001:10001`（非 root） | 配合 `read_only: true`、`cap_drop: [ALL]` |
| 数据持久化卷 | `/opt/gemini-hub/data` -> `/app/data` | 存放 `hub.db`、`lmdb/`、`media/`、`cookies/` |
| 独立主密钥挂载 | `/opt/gemini-hub/secrets` -> `/app/secrets:ro` | 存放 `master.key`，与 `data/` 完全分离 |

---

## 2. CI 构建与本机中转校验

CI 工作流 [`.github/workflows/image.yml`](../.github/workflows/image.yml) 在合并或手动触发时执行：
1. `uv sync --locked --all-groups` 与 `uv run pytest -q`（不执行格式化与类型检查）；
2. 验证 `web/` 目录存在后构建 `linux/amd64` 镜像（标签格式 `<repo>:<commit-sha>-gemini-hub`，禁止 `latest`）；
3. 启动临时非 root 只读容器验证：无主密钥拒绝启动、空池 `/health` 返回 `200`、`/ready` 返回 `503`、`/api/info` 返回 `200`、`/v1/models` 未授权返回 `401`，以及重启持久化；
4. 导出 `gemini-hub-linux-amd64.tar.gz`、`image-ref.txt`、`image-id.txt`、`source-commit.txt` 与 `SHA256SUMS` 为 artifact（**不 push 到任何镜像仓库**）。

### 本机下载与完整性校验

```bash
# 1. 下载对应 commit 的 artifact（切勿混用其他提交的产物）
mkdir -p /tmp/gemini-hub-release
gh run download <RUN_ID> --repo <OWNER/REPO> --name gemini-hub-linux-amd64 --dir /tmp/gemini-hub-release
cd /tmp/gemini-hub-release

# 2. 校验 SHA256 与元信息
shasum -a 256 -c SHA256SUMS   # Linux 上使用 sha256sum -c SHA256SUMS
cat image-ref.txt             # 必须以 -gemini-hub 结尾且包含完整提交 SHA
cat image-id.txt
cat source-commit.txt
```

> **OCI Index / Manifest / Config 双向运行时 ID 差异处理**
> 不同 Docker 存储后端在 `docker load` 后返回的 `.Id` 可能处于同一 OCI 信任链的不同层级：
> - **Index -> Config 方向**：若 CI 使用 containerd store 导出 OCI index digest（记录在 `image-id.txt`），而服务器使用旧版 Classic store（`.Id` 为 config digest），可在本机预先运行校验并生成可验证覆盖文件：
> ```bash
> python3 /path/to/repo/scripts/verify-oci-archive.py /tmp/gemini-hub-release --write-runtime-id
> ```
> - **Config -> Manifest/Index 方向**（如本机 Docker `save` 记录 config digest 至 `image-id.txt`，而服务器 Docker 29+ containerd store `docker load` 后 `.Id` 返回 OCI manifest digest）：无需改写 `image-id.txt` 或 `SHA256SUMS`。`upgrade.sh` 在 `docker load` 后若检测到 `.Id` 与预期不同，会自动调用 `verify-oci-archive.py --expected-runtime-id "$LOADED_ID"` 对完整密码学链（`index/manifest -> config -> 全部 layers SHA256/size 与 diff_ids -> manifest.json`）重新验真；仅当实际 `.Id` 为已验证链上的合法 config、已选平台 manifest 或已匹配父 index 摘要时才放行，并将对比证据单独写入 `.rollback/current-ci-image-id.txt` 与 `.rollback/current-runtime-id-evidence.txt`。
> - 对于 **Classic Docker 归档**（无 `index.json`），严格要求 config digest 等于 `image-id.txt` 与实际 `.Id`，任何不一致都会拒绝且**绝不**允许运行时覆盖。

---

## 3. 服务器部署前预检（不改动其他服务）

以已授权的 SSH 连接登录服务器并检查环境（**保持固定主机指纹校验，禁止关闭 StrictHostKeyChecking**）：

```bash
# 检查目标端口 18620 未被占用、现有服务与 cloudflared 健康、磁盘余量充足
# 若服务器通过 Snap 安装 Docker（/snap/bin/docker），Snap 沙箱默认限制访问 /opt 与宿主机 /tmp
# （例如 docker load -i /opt/... 或 /tmp/... 会报 no such file or directory）。
# Snap Docker 环境请将部署/产物暂存目录置于该 Snap 可访问的 $HOME 子目录下，或改用标准 docker-ce，且勿改动其他服务。
ss -ltnp | grep ':18620' || echo "18620 is free"
docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
df -h /opt
```

---

## 4. 初始化 `/opt/gemini-hub` 与主密钥/管理员密码

将部署所需文件（`compose.yaml`、`.env.example`、`scripts/` 目录下的运维脚本，以及校验后的构建产物）上传至服务器 `/opt/gemini-hub`（不上传源码、`.git`、`.venv` 或本机 `.env`）。

在服务器上执行初始化脚本：

```bash
cd /opt/gemini-hub
chmod +x scripts/*.sh

# 交互式初始化（自动生成独立 secrets/master.key，提示设置管理员密码并生成单引号包裹的 scrypt 哈希）
sudo ./scripts/init-prod.sh --dir /opt/gemini-hub --set-admin-password
```

若希望首次启动后在 HTTPS Web 界面通过 `/api/auth/setup` 完成一次性管理员初始化，可改用 `--skip-admin`：

```bash
sudo ./scripts/init-prod.sh --dir /opt/gemini-hub --skip-admin
```

脚本保证：
- 自动创建 `data/`（含 `lmdb/`、`media/`、`cookies/`）、`secrets/`、`backups/`、`.rollback/` 并赋权 `10001:10001`；
- 仅在 `secrets/master.key` 不存在时生成 32 字节随机主密钥（`0600`），**绝不覆盖已有主密钥，也不在终端打印密钥原文或密码哈希**；
- 创建 `.env`（`0600`），且写入 `HUB_ADMIN_PASSWORD_HASH='scrypt$...'` 时自动加单引号，防止 Compose 展开 `$` 符号。

---

## 5. 加载镜像与首次启动

可使用一键升级/上线脚本完成校验、加载、写入 `APP_IMAGE` 与健康检查：

```bash
cd /opt/gemini-hub
sudo ./scripts/upgrade.sh --dir /opt/gemini-hub --artifact-dir /tmp/gemini-hub-release --skip-backup
```

或手工按步执行：

```bash
cd /opt/gemini-hub
(cd /tmp/gemini-hub-release && sha256sum -c SHA256SUMS)
docker load -i /tmp/gemini-hub-release/gemini-hub-linux-amd64.tar.gz

# 核对架构与镜像 ID；若为 Docker 29 containerd 返回的 OCI manifest ID 且不同于 image-id.txt，可用下方命令核验链条
APP_REF="$(cat /tmp/gemini-hub-release/image-ref.txt)"
docker image inspect "$APP_REF" --format '{{.Os}}/{{.Architecture}} {{.Id}}'
# python3 /path/to/repo/scripts/verify-oci-archive.py /tmp/gemini-hub-release --expected-runtime-id "<LOADED_ID>"

# 将 APP_IMAGE 写入 .env 后启动（强制 --no-build --pull never）
docker compose up -d --no-build --pull never
```

### 验证空账号池启动结果

```bash
# 容器应运行为非 root 10001 且状态为 healthy
docker inspect gemini-hub --format '{{.Config.User}} {{.State.Health.Status}}'

# 空账号池下：/health 返回 200（ready: false），/ready 返回 503
curl -i http://127.0.0.1:18620/health
curl -i http://127.0.0.1:18620/ready
curl -fsS http://127.0.0.1:18620/api/info
curl -fsS http://127.0.0.1:18620/api/auth/status

# 未授权访问 OpenAI 接口必须返回 401
curl -i http://127.0.0.1:18620/v1/models
```

---

## 6. 配置 Cloudflare Tunnel 域名 `https://gemini.example.com`

> 仅在本地 `http://127.0.0.1:18620/health` 与认证边界验证全部通过后，再添加公网路由。

1. **检查 DNS 冲突**：在 Cloudflare Zero Trust / DNS 面板确认 `gemini.example.com` 无冲突记录，且保留其他服务的域名与路由不变。
2. **新增 Public Hostname 路由**（复用当前健康的 `cloudflared` connector）：
   - **Hostname**: `gemini.example.com`
   - **Service Type**: `HTTP`
   - **URL**: `127.0.0.1:18620`
   - 保持流式响应透传（确保不开启会缓冲 SSE 的额外压缩/缓冲规则；`cloudflared` 默认支持 SSE 分块透传）。
   - 确认 `.env` 中 `HUB_COOKIE_SECURE=true` 与 `HUB_TRUST_PROXY=true`（Compose 默认已开启）。
3. **公网冒烟与既有服务回归检查**：
   ```bash
   # 新服务 HTTPS 冒烟（不输出任何真实 Cookie 或凭据）
   curl -fsS https://gemini.example.com/health
   curl -i https://gemini.example.com/ready
   curl -i https://gemini.example.com/v1/models   # 应返回 401

   # 回归确认既有服务未受影响（例如无密钥访问应保持 401/正常响应）
   curl -i https://<existing-service-hostname>/v1/models
   ```

---

## 7. 首次导入账号边界说明

1. 管理员通过 `https://gemini.example.com` 登录管理后台（若采用 `--skip-admin`，请立即完成首次 `/api/auth/setup` 设置并验证登录态）。
2. 导入方式二选一（均禁止后台自动提取或收集 Google 账号密码）：
   - **方式 A（手工粘贴）**：在安全浏览器（推荐 Firefox 独立隐私窗口）登录用户本人授权的 Google 账号并打开 `gemini.google.com`，复制请求头中的 `Cookie`（必须包含 `__Secure-1PSID`，建议含 `__Secure-1PSIDTS`），之后直接关闭隐私窗口（**不要点击退出登录**）。
   - **方式 B（MV3 浏览器扩展显式导入）**：在管理后台「账号池管理」点击「下载浏览器扩展 (.zip)」并加载到 Chrome/Edge（详情见扩展包内 `安装说明.txt`）；生成 **5 分钟一次性配对令牌** 后，在已登录 `https://gemini.google.com/` 的活动标签页显式点击扩展导入（仅读取白名单 Cookie 并请求单个目标源权限）。
3. 通过扩展导入的新账号默认处于**已禁用**状态，且「导入成功」**仅代表保存成功，不代表登录态有效**。请在管理后台「账号池管理」执行「探测（Probe）」确认 `account_status == AVAILABLE` 与可用模型列表，设置合理权重与单账号并发上限（推荐初始 `max_concurrency = 1`），再手动启用账号。
4. 导入、探测并启用且健康后，`GET /ready` 将自动变为 HTTP `200`。
