# Gemini Hub 中文运维手册

本文档覆盖 `/opt/gemini-hub` 生产实例的日常巡检、备份与恢复、版本升级与回滚，以及安全运维红线。

> **安全红线提醒**
> - 严禁将 `.env`、`secrets/master.key`、`data/`、`backups/` 或任何包含 Cookie/API Key 的文件提交到 Git 或复制到非受控目录。
> - 严禁在命令行参数、工单或日志中打印真实 Cookie、管理员密码、`scrypt` 哈希或 `master.key`。
> - 所有维护操作仅针对 `gemini-hub` 服务，**不得停止或清理其他既有服务**，**禁止执行全局 `docker system prune`**。
> - 真实 Gemini APP 账号对话行为（A10）在导入真实授权凭据并完成验收前，视为**未验证**。

---

## 1. 日常状态与健康检查

| 检查目标 | 命令 / 接口 | 预期结果 |
|---|---|---|
| 容器运行与健康 | `docker inspect gemini-hub --format '{{.State.Status}} {{.State.Health.Status}} {{.Config.User}}'` | `running healthy 10001:10001` |
| 存活与管理端可用性 | `curl -fsS http://127.0.0.1:18620/health` | HTTP `200`，`status == "ok"`，`db == "ok"` |
| 对话流量就绪性 | `curl -i http://127.0.0.1:18620/ready` | 有健康账号时 `200`；空池或全部冷却/失效时 `503` |
| 日志查看（已内置脱敏） | `cd /opt/gemini-hub && docker compose logs --tail=100 -f gemini-hub` | 无明文 Cookie、`ghub_` Token 或代理密码 |
| 公网 HTTPS 隧道连通 | `curl -fsS https://gemini.example.com/health` | HTTP `200` |

> **说明**：当账号池为空或全部账号处于冷却/认证失效状态时，`/ready` 会返回 `503`，但 `/health` 仍保持 `200`，管理员仍可正常登录管理后台更换 Cookie 或解除冷却。

---

## 2. 数据备份（SQLite + LMDB + 媒体/Cookie 缓存）

备份脚本 [`scripts/backup.sh`](../scripts/backup.sh) 默认采用**在线一致性快照**并严格保持**数据与主密钥分离**：
- 当 `gemini-hub` 运行时，通过 `docker compose exec` 调用容器内 `sqlite3.Connection.backup()` 对 WAL 模式 `hub.db` 做一致性热备，并调用 `lmdb.Environment.copy(..., compact=True)` 压缩导出 `lmdb/`，同时打包 `media/` 与 `cookies/`；
- 生成的压缩包 `gemini-hub-data-<UTC>.tar.gz` 内附显式格式清单 `backup-manifest.json`（`format: "gemini-hub-data-v1"`），压缩包与 `.sha256` 权限固定为 `0600`，且**默认不包含 `secrets/master.key`**（避免加密库与解密密钥落入同一份备份导致密钥分离失效）。未初始化 `hub.db` 前默认拒绝备份（仅显式传 `--allow-empty` 时可生成 `has_hub_db: false` 快照）。

### 常用备份命令

```bash
cd /opt/gemini-hub

# 1. 标准在线数据备份（推荐，主密钥不打入数据压缩包）
sudo ./scripts/backup.sh --dir /opt/gemini-hub

# 2. 静默停机冷备（若需确保无正在写入的缓存文件，仅短暂停止 gemini-hub）
sudo ./scripts/backup.sh --dir /opt/gemini-hub --quiesce

# 3. 单独导出主密钥备份（仅在首次建库或轮换后执行，务必离线妥善保管到独立安全位置）
sudo ./scripts/backup.sh --dir /opt/gemini-hub --with-master-key
```

> **主密钥保管原则**：若丢失 `secrets/master.key`，`hub.db` 中已加密的账号 Cookie 将无法解密，只能重新导入账号凭据。请将 `master.key` 与日常 `data` 备份分别存放。

---

## 3. 数据恢复

恢复脚本 [`scripts/restore.sh`](../scripts/restore.sh) 具备以下安全护栏：
- 在**停止服务或改动 `data/` 之前**先校验 `.sha256` 校验和、归档路径安全（拒绝绝对路径、`..`、符号链接/硬链接与非 Hub 顶层条目）、显式格式清单（`gemini-hub-data-v1`）、**必需 `hub.db` 存在性**（仅在显式提供 `has_hub_db: false` 清单与 `--allow-empty-db` 时才允许空库恢复）、`PRAGMA integrity_check` 以及 Gemini Hub 核心表结构；任何不合法或错误类型的归档都会直接退出且不改动现网 `data/`；
- 停止 `gemini-hub` 前先对当前 `data/` 做一份安全快照至 `backups/pre-restore-data-<TS>/`；
- 自动清理残留 `-wal` / `-shm` / `lock.mdb`，恢复 `10001:10001` 属主与 `0700`/`0600` 权限；
- 支持 `--validate-only`（仅校验）与 `--no-start`（仅停止并恢复数据，供 `rollback.sh` 在切换镜像前调用）；独立运行时若原容器处于运行态则重启并轮询 `http://127.0.0.1:18620/health`。

### 恢复命令

```bash
cd /opt/gemini-hub

# 仅恢复 data/（使用当前 secrets/master.key）
sudo ./scripts/restore.sh \
  --dir /opt/gemini-hub \
  --archive /opt/gemini-hub/backups/gemini-hub-data-20261202T120000Z.tar.gz \
  --yes

# 若需同时恢复对应主密钥（仅在跨主机迁移或密钥损坏时使用）
sudo ./scripts/restore.sh \
  --dir /opt/gemini-hub \
  --archive /opt/gemini-hub/backups/gemini-hub-data-20261202T120000Z.tar.gz \
  --master-key-file /secure/offline/secrets-master-20261202T120000Z.key \
  --yes
```

---

## 4. 版本升级

升级脚本 [`scripts/upgrade.sh`](../scripts/upgrade.sh) 严格遵循只部署已验证制品流程：
1. 校验制品目录内 `SHA256SUMS`（如存在 `runtime-image-id.txt` 则一并校验 `SHA256SUMS.runtime`）；
2. 强制核验 `image-ref.txt` 包含提交 SHA 与 `-gemini-hub` 后缀；
3. 记录当前版本至 `.rollback/`（`prev-image-ref.txt`、`prev-image-id.txt`、`prev.env`、`prev-compose.yaml`）；
4. 自动执行一次 `scripts/backup.sh` 升级前数据备份；
5. 执行 `docker load`，核验架构为 `linux/amd64`；若 `.Id` 与预期不同（例如配置摘要 `image-id.txt` 在 Docker 29+ containerd store 上加载后 `.Id` 返回 OCI manifest 摘要，或索引摘要加载后返回配置/平台摘要），自动调用 `verify-oci-archive.py --expected-runtime-id "$LOADED_ID"` 核验完整密码学链，严禁放行未关联摘要或 Classic Docker 偏差，并将对比证据单独记入 `.rollback/current-ci-image-id.txt` 与 `.rollback/current-runtime-id-evidence.txt`（绝不篡改原 `image-id.txt` 或 `SHA256SUMS`）；
6. 更新 `.env` 中 `APP_IMAGE`（保持 `0600`），以 `docker compose up -d --no-build --pull never gemini-hub` 重建容器并检查 `/health`。

```bash
cd /opt/gemini-hub
sudo ./scripts/upgrade.sh \
  --dir /opt/gemini-hub \
  --artifact-dir /tmp/gemini-hub-release \
  --auto-rollback
```

---

## 5. 回滚流程

当升级后验证异常或业务出现退化时，执行 [`scripts/rollback.sh`](../scripts/rollback.sh)。带 `--restore-archive` 时严格遵循 **先校验归档 -> 停止服务 -> 仅恢复数据（`--no-start`）-> 切换 `.env` 中 `APP_IMAGE` 为目标正常镜像 -> 启动目标镜像** 的顺序，绝不会用坏版本打开恢复后的旧数据：

```bash
cd /opt/gemini-hub

# 仅回滚镜像版本到上一已验证镜像
sudo ./scripts/rollback.sh --dir /opt/gemini-hub

# 回滚到指定历史镜像并同时恢复升级前数据备份
sudo ./scripts/rollback.sh \
  --dir /opt/gemini-hub \
  --to-image-ref ghcr.io/your-org/gemini-hub:<prev-sha>-gemini-hub \
  --restore-archive /opt/gemini-hub/backups/gemini-hub-data-<TS>.tar.gz \
  --yes
```

若不再需要旧版镜像，仅可按明确镜像引用删除过期 `gemini-hub` 镜像（例如 `docker image rm <old-image-ref>`），切勿执行 `docker system prune -a`。

---

## 6. 管理员密码重置与紧急处置

- **正常修改密码**：登录后台调用 `POST /api/auth/password`（需提供当前密码），修改后会自动吊销其余所有活跃管理会话。
- **遗忘密码紧急重置**（需服务器本地权限）：
  1. 在 `/opt/gemini-hub/.env` 中用单引号设置新的 `HUB_ADMIN_PASSWORD_HASH='scrypt$...'`（可借助 `python3 -c 'import hashlib,secrets,getpass; ...'` 生成），临时将 `HUB_ADMIN_PASSWORD_SYNC=true`；
  2. 执行 `docker compose up -d --no-build --pull never gemini-hub` 重启应用使新哈希生效；
  3. **立即**将 `.env` 中 `HUB_ADMIN_PASSWORD_SYNC` 改回 `false` 并再次重启，防止后续配置覆盖管理员改密结果。
- **账号 Cookie 失效/风控**：在后台禁用或更新受影响账号 Cookie 并执行探测（Probe），调度器会以排空语义在现有请求结束后平滑切换至新凭据，无需重启容器。如需用浏览器扩展续期，可在「账号池管理」选择对应账号生成「刷新已有账号」一次性配对令牌（5 分钟单次有效），导入时会保留原有的标签、权重、并发上限、代理、指纹与启用状态。
