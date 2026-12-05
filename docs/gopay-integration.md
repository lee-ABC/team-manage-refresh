# GoPay 标准席位绑定码对接

本文为发布前实现与验证记录。用户在获知6 astra鉴权不可用后已明确要求提交/push/上线；部署结果以文末发布回执为准。验证阶段未配置真实API Key或导入真实母号。

`/admin/integrations/gopay` 复用管理员 Session / `X-API-Key`：

- `GET /status`：版本1及表/字段就绪核对。
- `POST /import`：接收 UUID `request_id`、固定 `source_instance=gopay-40`、正整数 `source_group_id`、母号 `email`、UUID `account_id` 和 `access_token`。
- `GET /requests/{request_id}`：读取原回执与当前未使用、未过期绑定码。

导入只对上游GET，核对当前 AT 身份、唯一所有者、完整成员/邀请、订阅到期与 `default` 标准容量。只处理指定空间；存在同空间 Team 时更新 AT。更新 Team、生成绑定码和请求回执同事务保存。相同请求不重发码；已有未用码和未知邀请占位从实际标准空位扣除；`prolite` 不参与。

导入的 Team 标记 `managed_seat_type=default`，标准席位专供绑定码。普通码、普通后台加成员和自动选 Team 排除这些 Team，旧 NULL 模式保持原路径。绑定码冻结 Team ID及 workspace ID，到期不晚于订阅。兑换只发一次明确 `seat_type=default` 的POST；未知保留原断点与占位，仅GET核对；明确4xx不消费码。同邮箱其他码的未知邀请阻止重复提交。

成员刷新与兑换共用 Team 锁，写前重验来源；生产关闭 autoflush 时显式 flush 断点状态后再核算占位。禁止把旧空间的响应写入已替换的母号，禁止后台删除母号/高级子号或手改绑定空间/容量。

Schema：Team增1个可空字段，RedemptionCode增3个可空字段；新建 `gopay_import_receipts`、`gopay_redemption_attempts`（包含 workspace身份），旧数据保持不变。使用现有SQLite增量迁移；重复迁移测试通过。`sqlalchemy[asyncio]` 补齐既有异步运行所需依赖；导入75秒总预算使用Python3.10可用的 `asyncio.wait_for`。

验证：`GOPAY_REPO=/home/leo/gopay .venv/bin/python -m pytest -q` 最终126项通过。跨仓库测试启动临时TLS/FastAPI/SQLite并调用真实GoPay Node客户端，真实API Key鉴权，验证幂等、更新AT、已用码过滤；只有上游GET用fixture替代，无真实母号副作用。未设置 `GOPAY_REPO` 时该跨仓库测试明确跳过。

独立6 astra代码/架构复核尚未返回：现有连接403或Key分组删除，不能宣称通过。用户随后明确授权直接提交/push/上线，本次保留复核缺口而不标记APPROVE/CLEAR。发布保留现有未跟踪 `docker-compose.deploy.yml`、环境和数据；先发布Manager验证迁移/接口，再发布GoPay和配置加密连接，不新增备份。

## 2026-12-05 发布回执

业务提交 `1bf04d5` 和Python3.10测试兼容提交 `9c27718` 均已push。北京时间16:57:19上线镜像 `team-manage-refresh:gopay-9c2771829e99`，镜像内32项专项测试为31通过、1项跨仓库可选跳过；本地完整126项此前已通过。迁移前后既有数据库行按原列摘要一致，新增字段/表验证正常，未导入真实母号或生成真实兑换码。

保留原环境、compose文件、数据卷与端口。部署沿用 `/opt/team-manage-refresh/docker-compose.yml` 和 `docker-compose.deploy.yml`，额外叠加 `/opt/team-manager-releases/gopay-integration-20261205/image.yml` 指向本轮镜像；后续容器操作应保留此镜像覆盖。

首次发布因Python默认UA探针被站点返回1010/403而自动恢复基线，核对实际Node调用后修正探针重新发布。本机健康200、公网及本机未鉴权401；随后新API Key经公网真实鉴权200。北京时间17:00:26，40 GoPay加密连接revision1已验证保存，不在代码/日志暴露Key；尚未调用真实批量导入。

没有新增备份。发布证据在 `/opt/team-manager-releases/gopay-integration-20261205/`，跨端连接及GoPay发布详见GoPay仓库 `docs/quota-team-manager.md`。独立6 astra复核仍不可用，按用户明确授权上线，不宣称复核通过。
