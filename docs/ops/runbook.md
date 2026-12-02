# VPS 日常运维速查手册（Runbook）

> 目标主机：`proud-pipes-7`  
> 运行用户：`monitoring`（API 服务、定时拉取、Futu OAuth 凭据与运行时数据目录均归属该用户）  
> 历史迁移记录见：[monitoring-user.md](monitoring-user.md)、[api-data-migration.md](api-data-migration.md)

---

## 1. 代码发版与重启服务

推送代码到 GitHub `main` 分支后，在 VPS 上拉取代码；若 `api/` 下 Rust 代码有变动则重新编译 release 二进制并重启服务（首次升级到 Rust 版前，确保已执行过 `api/deploy.sh` 或为 `monitoring` 用户安装 `rustup` 并更新 `/etc/systemd/system/monitoring-api.service`）：

```bash
# 拉取最新代码、按需重新编译 Rust API 并重启服务（以 root 执行）
su - monitoring -c 'export PATH="$HOME/.cargo/bin:$PATH"; git -C /opt/monitoring-metrics pull --ff-only && cargo build --release --manifest-path /opt/monitoring-metrics/api/Cargo.toml' \
  && cp /opt/monitoring-metrics/api/monitoring-api.service /etc/systemd/system/ \
  && systemctl daemon-reload \
  && systemctl restart monitoring-api

# 确认服务状态正常（active (running)）
systemctl status monitoring-api --no-pager

# 如涉及数据结构 / history.json / 告警逻辑变动，顺手触发一次拉取
su - monitoring -c "cd /opt/monitoring-metrics && /bin/bash ./scripts/push_data.sh"
```

> **提示**：以 `monitoring` 用户拉代码和执行 `cargo build --release` 可以保持仓库与 `api/target/` 文件属主始终为 `monitoring:monitoring`；若仅修改了 Python 抓取脚本而未改动 `api/`，可省去 `cargo build` 直接 `systemctl restart monitoring-api`。如果直接以 `root` 执行了 `git pull`，可补一句 `chown -R monitoring:monitoring /opt/monitoring-metrics`。

---

## 2. 手动触发数据拉取（切勿直接用 root 跑）

**正确方式**（必须切换为 `monitoring` 用户）：

```bash
su - monitoring -c "cd /opt/monitoring-metrics && /bin/bash ./scripts/push_data.sh"
```

### 如果不小心用 `root` 跑了 `bash push_data.sh`

会出现两个问题：
1. `root` 环境读不到 `/var/lib/monitoring/.futu/` 里的登录态，导致 `futu` 全部报 `exit 1` 并退回 CBOE / Yahoo 兜底；
2. `/var/lib/monitoring/data/` 下新写入的 JSON 文件和锁文件属主会变成 `root:root`，导致后续 `monitoring` 用户的 cron 与网页端「刷新」按钮报权限错误。

**修复命令**：

```bash
# 1. 把运行时数据目录属主改回 monitoring
chown -R monitoring:monitoring /var/lib/monitoring/data

# 2. 用 monitoring 用户重跑一次，确认 [futu] 恢复且输出 FETCH_OK
su - monitoring -c "cd /opt/monitoring-metrics && /bin/bash ./scripts/push_data.sh"
```

---

## 3. Futu CLI Token 过期与故障排查

当拉取日志出现 `[vix] futu failed` 或 `vix / vvix / skew / spx` 全部退回 `[cboe]` / `[yahoo_cffi]` 时：

```bash
# 1. 以 monitoring 身份直接测试一条 K 线，查看真实报错（不截断）
su - monitoring -c "futu kline US..VIX --ktype 2 --num 3 --format json"

# 2. 若提示未登录 / OAuth token 过期，重新登录即可（生成 monitoring 专属加密 token.json）
su - monitoring -c "futu auth login"

# 3. 验证单条查询恢复正常
su - monitoring -c "futu kline US..VIX --ktype 2 --num 3 --format json"

# 4. 触发一次完整拉取，确认输出里 vix / vvix / skew / spx 均回到 [futu]
su - monitoring -c "cd /opt/monitoring-metrics && /bin/bash ./scripts/push_data.sh"
```

> **注意**：不要把 `/root/.futu/token.json` 复制给 `monitoring`——Linux 下 `futu` 按「主机名 + 用户名」派生加密密钥，跨用户拷贝会解密失败。必须用 `su - monitoring -c "futu auth login"` 独立完成登录。

---

## 4. 公网 API 与数据验收

```bash
# 1. 健康检查
curl -s https://api.infidea.app/health; echo

# 2. 验证实时数据与 1 年历史接口（核对 HTTP/2 200、content-encoding: gzip、etag）
curl -sI --compressed https://api.infidea.app/api/data
curl -sI --compressed https://api.infidea.app/api/history
curl -sI --compressed https://api.infidea.app/api/alert-state

# 3. 查看告警历史轨迹（最近触发 / 升级 / 解除记录）
curl -s https://api.infidea.app/api/alert-history | head -c 500; echo

# 4. 查看本地落盘数据的时间戳、来源与各指标最新收盘日
python3 -c '
import json
d = json.load(open("/var/lib/monitoring/data/data.json"))
print("updated_at_beijing:", d.get("updated_at_beijing"))
print("sources_used:", d.get("sources_used"))
print("dates:", {k: v.get("date") for k, v in d["indicators"].items()}, "spx:", d["spx"].get("date"))
'
```

---

## 5. 服务日志、定时任务与推送测试

每日定时播报节奏（美股交易日，周末与 NYSE 节假日自动跳过）：
- **每日盘前播报**：`09:00 ET`（冬令时北京时间 `22:00` / 夏令时 `21:00`）→ 飞书 Card 2.0 + Bark `【盘前播报】市场监控状态`
- **每日盘后播报**：`23:30 UTC`（次日北京时间 `07:30`）→ 飞书 Card 2.0 + Bark `【盘后播报】市场监控状态`

```bash
# 查看 API 服务实时/最近日志
journalctl -u monitoring-api -n 80 --no-pager
journalctl -u monitoring-api -f

# 查看定时拉取日志（盘前 09:00 ET + 盘后 UTC 21:30 / 23:30，对应北京时间 21:00/22:00 与次日 05:30/07:30）
tail -n 80 /var/log/monitoring-metrics/fetch.log

# 查看 monitoring 用户的 cron 配置
crontab -u monitoring -l

# 更新 monitoring 用户的 cron（每日盘前播报 + 盘后拉取与播报）
crontab -u monitoring - <<'EOF'
0 13,14 * * 1-5 cd /opt/monitoring-metrics && DAILY_PUSH=premarket /bin/bash ./scripts/push_data.sh >> /var/log/monitoring-metrics/fetch.log 2>&1
30 21 * * 1-5 cd /opt/monitoring-metrics && /bin/bash ./scripts/push_data.sh >> /var/log/monitoring-metrics/fetch.log 2>&1
30 23 * * 1-5 cd /opt/monitoring-metrics && DAILY_PUSH=postmarket /bin/bash ./scripts/push_data.sh >> /var/log/monitoring-metrics/fetch.log 2>&1
EOF

# 测试飞书 + Bark 推送通道连通性（不修改任何数据文件）
su - monitoring -c "cd /opt/monitoring-metrics && MANUAL_PUSH=test /bin/bash ./scripts/push_data.sh"

# 手动用已缓存数据推送一次当前状态汇总（或测试盘前 / 盘后播报卡片样式）
su - monitoring -c "cd /opt/monitoring-metrics && MANUAL_PUSH=status-cached /bin/bash ./scripts/push_data.sh"
su - monitoring -c "cd /opt/monitoring-metrics && MANUAL_PUSH=premarket-cached /bin/bash ./scripts/push_data.sh"
su - monitoring -c "cd /opt/monitoring-metrics && MANUAL_PUSH=postmarket-cached /bin/bash ./scripts/push_data.sh"
```

---

## 6. 关键路径与属主一览

| 路径 | 预期属主 / 权限 | 说明 |
| --- | --- | --- |
| `/opt/monitoring-metrics` | `monitoring:monitoring` | 代码仓库目录（单向 `git pull --ff-only`，不存运行时数据） |
| `/opt/monitoring-metrics/.env` | `monitoring:monitoring` (`0600`) | 密钥与环境变量（`API_TOKEN`、`FRED_API_KEY`、`FEISHU_WEBHOOK_URL`、`BARK_URL`、`MM_OUT_DIR`、`FUTU_CLI`） |
| `/var/lib/monitoring/.futu/` | `monitoring:monitoring` (`0700`) | `monitoring` 专属 Futu CLI `config.json` 与加密 `token.json` |
| `/var/lib/monitoring/data/data.json` | `monitoring:monitoring` | 30 日实时仪表盘数据（`GET /api/data`） |
| `/var/lib/monitoring/data/history.json` | `monitoring:monitoring` | 近 1 年 7 条历史序列，供 `90D / 1Y` 懒加载（`GET /api/history`） |
| `/var/lib/monitoring/data/alert_state.json` | `monitoring:monitoring` | 预警回滞、24h 去重与数据源健康状态（`GET /api/alert-state`） |
| `/var/lib/monitoring/data/alert_history.json` | `monitoring:monitoring` | 最近 100 条告警触发 / 升级 / 解除轨迹（`GET /api/alert-history`） |
| `/var/lib/monitoring/data/monitoring-metrics-fetch.lock` | `monitoring:monitoring` | `push_data.sh` 并发执行锁 |
| `/var/log/monitoring-metrics/fetch.log` | `monitoring:monitoring` | cron 拉取日志（由 `logrotate` 按周轮转保留 8 份） |
| `/usr/local/bin/futu` | `root:root` (`0755`) | 全局可执行的 Futu CLI 二进制 |

---


## Rust 工具链的安装目录

因为 Rust 工具链不是装在 `root` 下的，而是按 deploy.sh 专门装在非 root 服务用户 **`monitoring`** 的家目录 **`/var/lib/monitoring/`** 里了（这样编译产物和缓存属主天然是 `monitoring:monitoring`，不会弄乱权限）。

你可以在 VPS 上这样确认：

```bash
# 查看 monitoring 用户下的 cargo / rustup 目录
ls -la /var/lib/monitoring/.cargo /var/lib/monitoring/.rustup

# 以 monitoring 身份查看版本
su - monitoring -c 'export PATH="$HOME/.cargo/bin:$PATH"; rustc --version && cargo --version'
```

另外顺带提一句 Rust 的特性：
**运行时**其实完全不需要服务器上装 Rust 环境——`monitoring-api` 是已经编译好的原生二进制（`/opt/monitoring-metrics/api/target/release/monitoring-api`），直接由 Linux 内核加载运行；`/var/lib/monitoring/.cargo` 里的工具链只有在你以后修改 `api/` 代码、需要在 VPS 上重新执行 `cargo build --release` 时才会用到。

*本文仅记录常用运维与排障命令，不含任何密钥、Token 或 Webhook 地址。*
