# PRiSM Neo AstrBot 插件

将原 PRiSM Neo 后端与 Koishi 前端能力合并为 AstrBot 原生插件，直接连接旧版 PRiSM Neo PostgreSQL 数据库，尽量保持原有生产数据兼容。

## 功能特性

- 直接读写旧 PRiSM Neo 数据库，不需要再单独启动后端服务。
- 兼容旧表结构：用户、绑定、钱包资产、会话、计费规则、账单记录、兑换记录等。
- 支持入场、离场结算、当前账单、历史记录、钱包、物品、兑换码、门锁临时密码。
- 支持管理员给用户加硬币、扣硬币。
- 新用户在入场或管理员加钱时会自动注册，保留旧 Koishi 使用体验。
- 支持 TTLock 门锁临时密码，可配置入场后自动获取密码。

## 安装方式

### 方式一：AstrBot 插件管理导入

1. 将 `astrbot_plugin_prism_neo.zip` 导入 AstrBot 插件管理。
2. 在 AstrBot 对应 Python 环境中安装依赖：

```bash
pip install -r requirements.txt
```

如果使用 `astrbot_launcher`，请使用实例自带的 Python，例如：

```powershell
& "C:\Users\Administrator\.astrbot_launcher\instances\<实例ID>\venv\Scripts\python.exe" -m pip install -r "插件目录\requirements.txt"
```

### 方式二：手动放入插件目录

将整个 `astrbot_plugin_prism_neo` 文件夹复制到 AstrBot 插件目录，然后重启 AstrBot。

## 依赖

```text
asyncpg>=0.29.0
httpx>=0.27.0
```

## 配置说明

| 配置项 | 说明 |
| --- | --- |
| `database_url` | 旧 PRiSM Neo PostgreSQL 数据库连接地址 |
| `currency` | 货币显示名，例如 `硬币`、`猫粮` |
| `admins` | 管理员平台用户 ID 列表，例如 QQ 号字符串 |
| `broadcast_targets` | 预留广播目标 |
| `pm_on_logout` | 预留离场私聊通知目标 |
| `redeem_on_register` | 注册后自动发放的礼包 ID，填 `0` 表示关闭 |
| `auto_lock_on_login` | 入场成功后是否自动获取门锁密码 |
| `logout_confirmation` | 预留离场二次确认开关 |
| `door.client_id` | TTLock clientId |
| `door.access_token` | TTLock accessToken |
| `door.main_lock_id` | 主门锁 ID |

数据库连接示例：

```text
postgresql://<用户名>:<密码>@127.0.0.1:5432/<数据库名>
```

> 上线前建议先备份生产数据库，并优先用测试库验证。

## 用户指令

| 指令 | 说明 |
| --- | --- |
| `/register` | 注册当前用户 |
| `/login`、`/入场`、`/上机` | 入场并开始计费 |
| `/logout`、`/离场`、`/退场`、`/lo`、`/出场`、`/下机` | 离场结算并扣费 |
| `/billing`、`/账单`、`/b` | 查看当前账单 |
| `/wallet` | 查看钱包余额 |
| `/items` | 查看物品/资产 |
| `/history [数量]` | 查看自己的历史记录 |
| `/lock` | 重新获取门锁临时密码 |
| `/redeem <兑换码>` | 兑换已有兑换码 |
| `/j` | 查看当前店内人数与入场玩家 |

## 管理员指令

管理员需要将平台用户 ID 写入 `admins` 配置。

| 指令 | 说明 |
| --- | --- |
| `/add @用户 金额` | 给用户增加货币；用户不存在时自动注册 |
| `/mj @用户 金额` | 扣除用户货币；余额不足则失败 |
| `/list` | 查看当前入场用户列表 |
| `/ahistory <用户> [数量]` | 查看指定用户历史记录 |

## 常用示例

```text
/入场
/lo
/j
/wallet
/billing
/add @张三 20
/mj @张三 10
/lock
```

## 数据库兼容说明

插件直接使用旧 PRiSM Neo 的 Prisma 表结构，不会自动迁移数据库。主要使用的表包括：

- `User`
- `Bind`
- `Asset`
- `UserAsset`
- `UserAssetLog`
- `Session`
- `BillingRule`
- `BillingRecord`
- `Present`
- `Redeem`
- `RedeemRecord`

如果旧数据库结构被手动改过，请先在测试库验证。

## 门锁说明

配置 `door.client_id`、`door.access_token`、`door.main_lock_id` 后可使用 `/lock` 获取临时密码。

开启 `auto_lock_on_login` 后，用户 `/入场` 成功时会自动返回门锁临时密码。

## 注意事项

- 请不要将真实 `database_url`、TTLock `access_token`、数据库 dump、`.env` 文件提交到 GitHub。
- 建议 GitHub 仓库只包含 `astrbot_plugin_prism_neo` 插件目录，不要把旧 Koishi、NapCat、数据库备份一起提交。
- 如果从旧服务器迁移数据库，请优先使用 `pg_dump`/`pg_restore` 做完整备份与恢复。
