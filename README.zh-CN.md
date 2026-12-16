# Vaultwarden Dropbox Backup 中文部署指南

本项目通过 Dropbox 官方 Python SDK 备份 SQLite 版 Vaultwarden，不使用 rclone。当前仍为预发布版本，请保留旧备份服务，直到真实恢复演练成功。

## 安全设计

- 使用 SQLite 在线备份及完整性检查；同时归档附件、Sends、配置和常见 RSA 密钥。附件和数据库不是原子快照；严格一致性需要维护窗口或文件系统快照。
- age 公钥加密：NAS 只保存公钥，私钥离线双份保管。临时数据库和密文位于 tmpfs，注意交换分区及容量。
- OAuth Refresh Token 自动刷新；核对 account_id，上传后校验大小、内容哈希、文件 ID 和版本。
- 新目录 /vaultwarden-v1 与旧备份隔离。默认不删除；只有新备份验证成功、分页完整、版本未变化后才可按规则删除。

## 群晖部署

1. 在可信电脑上执行 age-keygen -o vaultwarden-restore-key.txt，然后 age-keygen -y vaultwarden-restore-key.txt 获取公钥。不要将私钥上传到 GitHub 或 NAS。
2. 克隆仓库至独立目录，复制 .env.example 为 .env，设置实际数据目录、具有只读数据权限的 UID/GID、AGE_RECIPIENT 和 WORK_SIZE。创建 state 目录，确保该 UID 可写。
3. 在本地安全复制旧 .dropbox_uploader 配置，运行 python3 migrate_legacy.py /private/path/.dropbox_uploader 导入三个 OAuth 凭据。不要预先创建 secrets 目录；若已存在空目录可用 rmdir 删除。或手工创建三个 secret 文件。设为 0600，确保容器 UID 可读。不要修改或删除旧容器配置。
4. 在 Dropbox 网页端 App Folder 内创建 vaultwarden-v1 子目录。检查 account_info.read、files.metadata.read、files.content.write 权限。
5. docker compose build，然后 docker compose run --rm backup account-id。核对账户，写入 .env 的 DROPBOX_ACCOUNT_ID。
6. docker compose run --rm backup check，再运行 docker compose run --rm backup backup。确认退出码为 0，Dropbox 中存在对应密文。
7. 下载最新备份到可信机器，用 age -d -i 私钥文件 -o backup.tar.gz 下载的密文文件 解密，在新的私有空目录中解包，运行 sqlite3 db.sqlite3 'PRAGMA integrity_check;'；用同版本独立 Vaultwarden 实例验证登录、密码条目和附件。
8. 多次成功备份和恢复验证后，再关闭旧任务。DSM 每日 01:00 调度 docker compose run --rm backup backup，开启任务失败提醒。

## 保留与提醒

默认保留最近30天全部备份、最近12个UTC自然周和12个自然月各最新一份，以及至少7份最新备份；各策略取并集。ENABLE_PRUNE=false 默认仅预览。启用前检查日志和恢复演练。每次最多删除50份，仅清理新格式文件，旧备份不会被选中。

可选 Telegram 或 HTTPS Webhook 失败提醒：参照英文 README 创建 notifications/config.json，并添加 -f compose.notifications.yaml。不要将真实配置提交到 Git。

发布后可以使用 compose.image.yaml 并设置 BACKUP_IMAGE 为经过验证的 GHCR 版本或 digest；使用两份 Compose 文件，要求支持 !reset 的 Docker Compose（2.24.4+ 推荐）。旧版 Compose 可继续本地构建。AMD64/ARM64 发布前分别运行测试。

更多权限、恢复操作、限制及示例见 [English README](README.md)。

### 预览镜像

发布工作流可从 main 手动运行，或在 main 的发布工作流文件变更时自动运行；双架构测试通过后发布 `preview-<12位commit SHA>`。仅用于测试，不是稳定版本，不发布 latest。GHCR 可能需要仓库所有者调整包可见性后才支持匿名拉取。
