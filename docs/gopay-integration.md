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

## 2026-12-06：邀请HTTP 200立即完成兑换

- 按用户明确选择，仅调整GoPay绑定标准席位兑换：邀请POST实际返回HTTP 200，就将原兑换码、使用记录及邮箱映射在同一事务收尾为成功。响应体为空或包含业务错误字段也不覆盖此HTTP状态口径；不以随后成员/邀请列表能否立即看到邮箱作为成功门槛。成功文案为“邀请已发送”，不代表客户已接受邀请。
- HTTP 200路径省去邀请后的四个上游GET；相同码、相同邮箱的已完成请求直接读取本地成功收据，不再次查询或邀请。其他邮箱、空间改绑及来源变化仍受原身份校验保护。非200的明确拒绝、未知结果及本地提交失败保持原处理，不重发未知邀请。
- 新收据状态`accepted`表示HTTP 200已记账但列表尚未观察到，继续占用一个标准席位。后续原生刷新确认该邮箱后转为`invited`，不会重复记账或重复扣位；之后真实移除可以正常释放容量。刷新、重新导入和同邮箱第二个兑换码不能绕过该占位。
- 修复管理员状态同步把绑定码`redeeming`重置为`unused`的问题；未确认请求由原收据负责收尾，包括等待期间到期的码。前端保留“待核对”及明确邀请拒绝信息，不再被通用409改写成席位已满；更新兑换页脚本缓存版本。
- 不合并上游v0.2.7，本地3个定制提交保持。无schema/env/依赖变更，不改40 GoPay，不发送真实测试邀请，也不新增备份。
- 验证：原代码先复现6项新增后端回归失败；修复后38项后端定向及2项前端测试通过；含真实Node/TLS/FastAPI/临时SQLite跨端验证的全量133项Python测试通过（1条既有依赖弃用警告）。Python3.10语法与diff检查通过。独立复核及发布结果完成后追加，不预先宣称上线。

### AT刷新核查（只读）

Manager已有定时刷新功能，线上配置为每300分钟检查、到期前2小时尝试刷新。GoPay导入接口当前只传AT，新导入的5个可用母号没有RT/Session Token，被刷新任务跳过；AT的JWT到期时间集中在2026-12-15至2026-12-16。已有Team89保留RT及client_id，但其母号订阅已到期。GoPay更新后的AT不会自动推送Manager，重新导入同空间时才会更新。本轮仅核查，不调整刷新间隔、不增传凭据、不触发真实刷新或登录。

### 邀请200策略发布回执

- 业务提交 `45b2bca` 已push，179于 **2026-12-06 北京时间12:37:23** 加载镜像 `team-manage-refresh:invite200-45b2bcadbd1d`，容器运行正常，RestartCount=0。40 GoPay未修改或重启。
- 本地全量133项Python测试及2项Node前端测试通过；服务器独立Python3.10候选38项通过、1项跨仓库测试按预期跳过（本地已完整执行），服务器2项Node测试通过。没有向真实账号发送测试邀请。
- 切换前后9张既有业务表逐表行数及内容摘要一致；环境、原compose、数据卷与端口保持。公网/本机页面200、管理员鉴权401、脚本缓存版本/摘要、容器内源码摘要均核验通过。此前人工核对完成的客户兑换记录保持。
- 两路原生独立代码/架构复核均未返回结果，已结束等待；本轮没有独立APPROVE/CLEAR，不将主执行测试代称为独立复核。已告知该验证缺口后按用户既有授权发布。
- 未新增备份。发布工件位于 `/opt/team-manager-releases/invite200-20261206/`；后续容器操作沿用原两个compose文件，并叠加该目录的 `image.yml`。旧镜像仍保留，发布失败恢复脚本明确使用原镜像覆盖，避免回到无GoPay集成的默认镜像。
- 原容器PID1为shell，发布时向固定旧容器内的实际ASGI进程发送SIGTERM完成正常退出，没有强杀。文档回执另行同步，不再次重启服务。

## 2026-12-06：GoPay母号Session定时刷新及工作台时间

GoPay导入可私有传递已有浏览器Session，Manager在保存前通过Session接口取得AT并核验邮箱、目标工作空间、所有者和订阅。凭据加密保存；旧AT-only导入仍兼容，缺省Session不会清除同母号已有凭据。新增受管理员/API Key保护的 `POST /admin/integrations/gopay/refresh-credentials`，只补齐已关联母号的凭据，不生成兑换码或邀请。

有效GoPay母号有Session时按设置中的定时检查间隔每轮刷新；普通Team继续原提前刷新窗口。到期母号跳过，单个失败不阻断后续母号。来源CAS和原Team锁防止将旧会话写入新母号；刷新失败保留原凭据。SessionCookie支持分片与响应轮换，不跟随重定向，不输出令牌。

Team新增可空 `last_token_refresh_at`，增量迁移不伪造历史。Session导入、会话补齐/定时刷新、原RT/ST成功刷新与凭据在同一次提交中保存时间；失败、有效AT直接复用及成员同步不更新时间。更换所有者清除旧刷新时间。工作台邮箱下方以11px显示“上次刷新：日期时间”，沿用现有时区/分钟格式，无记录显示“未刷新”。

成功刷新表示接口返回的AT已核验并保存，不保证AT有效期延长；真实只读pilot返回HTTP200且身份通过，但AT和到期时间未变化。现有5个有效GoPay母号待发布后通过专用凭据接口补齐；Team89已到期排除。不重放历史兑换/邀请，保留已上线邀请HTTP200成功语义；不新增备份。独立审查代理本轮无返回，未计为审查通过。本地全量155项及6子用例通过，含真实Node→HTTPS→FastAPI→SQLite跨端测试；最后样式改动后渲染用例重新通过。GoPay相关70项通过、1项可选SQL跳过。发布回执另记。

### Session刷新发布与回填回执

业务 `573abb3` 已push；179 Manager于北京时间2026-12-06 13:08:53加载镜像 `team-manage-refresh:session-refresh-573abb30d3be`，Running且RestartCount=0。候选Python3.10专项60项（59通过、1跨仓库可选跳过）、独立显示用例及2项JS通过；本地全量155项和6子用例通过。增量迁移新增时间列且旧行NULL，原9表逐列摘要保持；卷/端口/环境/compose保持，无新增备份。

40 GoPay业务 `52a9426` 于13:10:31加载PID2104075，20项发布和7项功能检查通过，维护0/0，监听5运行13暂停保持。继承已上线的 `36ef091`，未覆盖其他工作区改动。

13:11:26先对GoPay1157→Manager99实际补齐并独立读回，再完成1154→96、1155→97、1156→98、1086→100；5成功、0失败，最后于13:11:54保存。全部已加密保存Session和AT、状态active、刷新时间真实持久化。Team89到期排除。业务9表按非凭据列核验无变化，其他Team凭据保持；没有新增码/邀请/兑换操作，未改原300分钟及2小时设置。生产启动日志确认300分钟刷新调度已启动。

本机及公网工作台HTTP200，5行时间与数据库一致，邮箱下方11px显示；公网CDN会混淆邮箱文本，因此按Team复选框ID核验行，不把混淆误判为缺账号。Session返回的AT可能仍是缓存有效值，本轮不声称延长有效期。发布证据 `/opt/team-manager-releases/session-refresh-20261206/`。文档同步不重启。
