# 安全设计与加固清单

> Alpha Finance Radar 平台 · 本地电脑与远程 PG 服务器的安全
> 更新：2026-08-30（外部访问事件处置后）

## 一、事件记录（2026-08-30）

审计核对了登录记录和研报访问记录，确认该次访问来自已注册用户。随后移除了旧管理员账号，并更换了共享邀请码。

## 二、当前安全态势（多层）

| 层 | 机制 | 状态 |
|----|------|------|
| 边缘 | Cloudflare Tunnel（唯一入口，无端口暴露） | ✅ |
| 边缘 | HTTPS + CF Bot 防护（拦截无 UA 脚本扫描） | ✅ 自动 |
| 应用 | JWT 鉴权，所有 /api/* 需 Bearer Token | ✅ |
| 应用 | OpenAPI schema / `/docs` / `/redoc` 默认关闭（`app.docs_enabled: false`），不再公开接口地图 | ✅ 11-30 |
| 应用 | 注册码门槛（.env `AUTH_INVITE_CODE`，已随机化） | ✅ 本轮 |
| 应用 | admin 账号已删除，超级管理员由 `SUPER_ADMIN` 指定 | ✅ 本轮 |
| 主机 | 服务只监听 127.0.0.1（局域网不可直达） | ✅ |
| 数据 | PG 仅密码认证 + 公网 IP 白名单未知 → **待加固** | ⚠️ |

## 三、本地电脑防护（已具备）

1. 9001 只绑回环，外部无法绕过 Cloudflare 直连
2. cloudflared 出站连接，路由器零端口映射
3. 电脑防火墙默认拦截入站（Windows Defender 默认配置即可）
4. 敏感凭证全在 `.env`（git 忽略）

## 四、PG 服务器加固清单（重要，待执行）

部署远程数据库时应核对以下配置。

1. **改强密码**（若是弱密码/默认密码，改 32 位随机串，同步 .env PG_PASSWORD）
2. **IP 白名单**：pg_hba.conf 限制来源 IP = 本机公网出口 IP（Cloudflare 不代理
   PG 连接，直连 IP 固定），或云安全组只放行 9002 ← 你的 IP
3. 改默认端口 9002 → 随机高端口（可选，配合白名单后非必需）
4. `postgresql.conf: listen_addresses` 不用 `*` 若有内网方案
5. 定期 `pg_stat_activity` 审计异常连接（本档「运维手册」有示例 SQL）

## 五、应用层后续加固（建议优先级）

1. **登录限速**（同 IP 5 次失败锁 10 分钟）——防撞库，当前未做
2. Cloudflare Access 邮箱 OTP 门禁（Zero Trust 免费 50 用户）——登录页完全不露
3. JWT 短有效期（当前 12h）+ refresh token 机制
4. 注册码改为一次性邀请码表（一人一码可撤销），替换单一静态码

## 六、处置记录

| 日期 | 动作 |
|------|------|
| 08-30 | 停服务审计 → 确认非攻击 → 删除 admin 账号 → 注册码随机化→ 服务保持关闭待用户确认后重启 |


### 2026-11-12 历史问题与处理记录

| 根因 | 处理方案 | 验证 |
|---|---|---|
| 非 /api 旧管理接口未受全局鉴权覆盖 | 逐项加 require_admin，health 保持开放 | 未认证请求 401 回归通过 |
| SQL 根节点检查漏过写入 CTE、多语句、INTO 和行锁 | 全树检查、schema 校验及事务级只读 | SQL guard 和事务回归通过 |
| 客户端 session_id 未与身份关联 | HTTP 入口按 user_id 命名空间隔离 | 不同用户相同 ID 得到不同内部会话 |
| FastAPI 默认开启 `/openapi.json`，未登录即可拿到全部路由与参数 schema | `app.py` 按 `app.docs_enabled`（默认 false）传 `docs_url/redoc_url/openapi_url=None`；中间件里那几条 `/docs`、`/openapi.json` 白名单是无效条目（非 `/api` 前缀本就不拦截），一并清理 | `/openapi.json`/`/docs`/`/redoc` 均 404，`/health` 200，`/api/reports` 无 token 401；开关置 true 后 `/docs` 与 `/openapi.json` 恢复 200 |

完整边界与待办见 [技术审核](technical_review.md)。
