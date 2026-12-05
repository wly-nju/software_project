# 票遇：活动票务与报名桌面原型

版本1.0.1，Python 3.11 / Tkinter / SQLAlchemy / MySQL。M01～M11的业务入口已接入：账号权限、活动配置审批、多条件查询、整单购票与模拟支付、候补递补、退票及取消退款、转赠、在线与离线检票、消息、名单统计和审计。外部支付、退款、实名资料与微信渠道使用模拟流程，按当前课程原型范围验收。

## 在本机继续运行

在本目录打开PowerShell。已有`.venv`和本地配置时：

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m ticketing schema-status
.\.venv\Scripts\python.exe -m ticketing gui
```

本机结构已增量升级至revision=4、40张表，原数据和旧版本摘要保留。若状态不是当前版本，执行`schema-upgrade`，不要重新建库。本机验证用的合成账号均会清理；首次平台管理员需本人设置：

```powershell
.\.venv\Scripts\python.exe -m ticketing init-admin --username platform_admin
```

交互输入两次密码；已有管理员时拒绝重复预置。平台账号与MySQL账号分别管理。

## 从空环境安装

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m pip install --no-build-isolation --no-deps -e .
Copy-Item -LiteralPath config.example.toml -Destination config.local.toml
```

按`sql/README.md`创建专用库账号，再在`config.local.toml`填写本机配置。该文件含密码，仅保存在本地。空库执行：

```powershell
.\.venv\Scripts\python.exe -m ticketing db-check
.\.venv\Scripts\python.exe -m ticketing schema-init
.\.venv\Scripts\python.exe -m ticketing init-security
.\.venv\Scripts\python.exe -m ticketing schema-status
```

已有revision=1～3的库使用`schema-upgrade`。迁移只接受已知版本和定义摘要，追加缺少的表及版本记录；不删除重建业务表。MySQL DDL会隐式提交，发生异常应先检查实际结构。`schema-status`检查版本、摘要和表清单，不声称检查全部手工结构改动。

首次`init-security`生成`security.local.toml`并将三个指纹绑定至数据库。后续必须使用原文件，丢失或不匹配时拒绝自动换钥。数据库配置、私有密钥和`offline.local.sqlite`均已排除Git与构建包，请私下备份。锁文件记录本次Python 3.11/Windows验证版本，不包含本机路径或凭据。

## 界面操作路径

界面启动后连接本机数据库，失败时可改配置后重新连接。十个页面按当前身份显示操作入口，所有用例仍重新读取服务端权限。

1. **登录与注册**：注册普通账号、密码登录或模拟微信登录；管理员独立账号，不能混入普通角色。
2. **活动浏览**：关键词、城市、场馆、日期、分类、价格、免费/收费与状态组合筛选，切换排序，查看详情、图片及预约提醒。
3. **活动管理**：普通账号申请创建；管理员批准后获得该活动组织者权限。组织者添加场次、区域、座位及票种，提交完整内容审核；管理员通过后按计划发布或明确人工发布。错过的计划节点不自动补发。
4. **观演人与下单**：添加DEMO合成观演人、确认本人模拟实名；选择活动、场次、票种和座位，加入1～4张同场次清单。首次提交后保留请求号，重试返回原结果；新一次购票须明确新建清单。观演人表格支持Ctrl/Shift多选，批量候补逐人反馈，不受四张购票限制。
5. **我的订单与消息**：查看本人订单及子票；模拟支付成功、失败、取消或暂缓回调。同请求只生效一次；失败重付须新建支付尝试，原15分钟期限不顺延。消息可标已读、模拟推送成功或失败，失败任务可自动重试。
6. **授权与日志**：管理员创建独立管理员、授予/撤销指定活动组织者或指定场次检票权限。旧会话下一次在线操作立即读取新权限。
7. **电子票与候补**：查看当前持票和二维码、保存二维码图片；免费取消、单张/多张退票、模拟退款、候补退出、发起/接收/撤回/拒绝转赠及原路转回。退款始终回原支付账户。
8. **在线与离线检票**：选授权场次，使用扫描器输入或读取二维码图片。先联网下载本场加密资料，断网可在检票时段内记录；恢复联网自动上传并逐条确认。模拟断网按钮只暂停后台上传，便于演示。退出登录禁用缓存，保留未上传的加密记录。
9. **变更取消与退款**：先在活动管理中载入活动/场次，再用表单建立草稿修改或核心修改提案，可修改/增加场次票种区域座位，审核前展示提案。已发布活动核心修改须重审并暂停新售票；原待支付单按旧价继续原期限。管理取消申请、直接取消、退款比例和批次，结束后标缺席。
10. **名单统计与复核**：活动、场次、票种、状态及时间组合查询并导出UTF-8 BOM CSV；空结果保留表头。组织者资料脱敏，管理员完整资料需填写用途并留痕。查看三级容量统计，审批误检票/缺席更正、复核离线异常，按执行者、时间、类型及对象查询/归档日志。

## 已确认的业务边界

- 同场次证件身份全局唯一占位，待支付、已报名、退票中、已检票和缺席分别按规则占用；同座位唯一。整单任一冲突全部回滚，截止前受理请求仍检查当前状态和库存。
- 免费子票立即报名；收费子票15分钟付款，实际支付时间必须严格早于截止时间。混合订单超时保留已报名免费票，仅取消未付款收费票。
- 渠道结果先落库再应用回调；重复不重发票，关闭后成功付款触发原路异常退款，不恢复原票。重启恢复已落库结果、超时、候补、转赠到期、缺席和推送任务。
- 免费取消须早于开演24小时；收费退票早于7天全退，7天起至3天前收10%，3天起至24小时前收30%，24小时及以后拒绝。人民币2位小数，手续费四舍五入，退款额为原价减手续费。延期全退限未检票且在新开演前申请。
- 名额释放及合法扩容优先按持久顺位递补；免费直接报名、收费锁定15分钟。选座候补取所属区域内按编号排序第一个空座。报名截止停止新递补。
- 转赠仅已支付未检票的有效收费票；每票一次向外转赠，仅可转回原购买者。接收者先模拟实名且无同场有效票。等待时锁定检票/退票；到发起24小时或开演前30分钟较早时刻终止。成功后永久撤销旧凭证并生成新凭证，转回不复活旧凭证。
- 检票时段为开演前60分钟至开始后30分钟，结束时刻不再核销。重复扫描返回首次事实；取消后不恢复资格。误检票/误缺席只能由组织者申请、管理员审批，保留原事实并换新凭证。离线资料须在场次结束后24小时内同步；超时记录转管理员复核。
- 场次取消立即使票失效，退款失败仍失效；进行中取消时，不论取消原因，已检票付费票全额退款，已检票免费票仅标记失效。主办方原因的已检票退款可由管理员在批次启动前调整比例并填写原因，启动后冻结，失败重试沿用冻结比例。演出完全结束后再取消，已检票和缺席票不退款。
- 提醒订阅去重且可取消，不占票、不增加候补。站内通知与模拟外部推送分别持久记录；推送失败重试不重复创建站内通知、不延长付款期限。

## 待决定及实际验证范围

补充决策已确认：离线资料在场次结束后24小时内同步，超时交管理员复核；活动进行中因非主办方原因取消时，已检票付费票同样全额退款。真实身份认证、支付、退款和微信能力可继续使用模拟服务。

验收对象为桌面应用，不包含移动端。桌面真人任务验收仍需本人按实验要求组织和记录，不能用自动化界面检查代替。桌面原型使用同进程业务后端和本机MySQL；`serve`适配器仅监听127.0.0.1，用于HTTP验证。没有生产HTTPS部署；不能据本机结果声称已满足生产传输要求或全年99.9%可用率。指定性能测试在本机16核、约32GB环境执行，强于原8核16GB基准，须如实注明。所有人工审查由本人实际完成。

## 工程结构与UML对应

| 模块 | 主要源码（src/ticketing内） |
|---|---|
| M01身份授权 | application/auth.py、identities.py；domain/access.py |
| M02活动配置 | application/catalog.py、changes.py；domain/catalog.py |
| M03查询提醒 | application/search.py、availability.py、notifications.py |
| M04订单支付 | application/booking.py、payments.py、ticket_store.py；domain/orders.py |
| M05候补 | application/waitlist.py |
| M06退票取消延期 | application/refunds.py、cancellations.py、changes.py |
| M07转赠 | application/transfers.py |
| M08检票更正 | application/checkins.py；infrastructure/offline.py、qrcodes.py |
| M09消息 | application/notifications.py、maintenance.py |
| M10名单统计 | application/reports.py；ui/reporting.py |
| M11审计 | application/context.py、reports.py |

`application/runtime.py`组合服务，GUI与本地HTTP适配器复用；`workflow.py`统一票据锁、占位释放、凭证撤销和主订单刷新。MySQL唯一约束兜底实名、座位、请求、流水及有效凭证；应用自有请求事务使用READ COMMITTED及命名请求锁，不修改数据库全局隔离级别。付款结果与业务效果分开持久化；业务修改、审计及通知同事务提交。

身份原文及电话经认证加密，跨账号身份键使用独立HMAC；数据库只存检票凭证摘要。组织者脱敏，检票人员无身份证/电话字段。账号密码为随机盐scrypt，登录会话仅在进程内，重启需重新登录。审计文本会屏蔽意外粘贴的证件、完整电话及凭证。拥有本机数据库管理权限属于应用外边界。

MySQL金额字段保留既有DECIMAL(18,6)，用例入口强制人民币2位小数，避免隐式数据库舍入。`sql/001`、`002`、`003`分别保留旧版完整导出；`004_complete_full.sql`为当前完整定义，供审查，不替代版本化初始化/迁移。

## 验证和构建命令

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m pytest -q --mysql --mysql-race
.\.venv\Scripts\python.exe -m pylint src/ticketing tests scripts
.\.venv\Scripts\python.exe -m compileall -q src tests scripts
.\.venv\Scripts\python.exe -m ticketing gui --smoke-test
.\.venv\Scripts\python.exe scripts/verify_gui.py
.\.venv\Scripts\python.exe scripts/verify_recovery.py
.\.venv\Scripts\python.exe scripts/benchmark.py --confirm-dedicated-db --output ../evidence/complete-performance-release.json
.\.venv\Scripts\python.exe -m build
```

不加开关时MySQL用例明确跳过；显式加开关后连接失败会报错。普通实库用例事务回滚，竞争/恢复/压测和界面验证临时提交带标记UUID的合成资料，按本次关联图定向清理并核对原记录摘要。压测应单独运行，逐请求保留成功、拒绝及失败样本。不要对不受控的生产库执行这些合成数据验证。
1.0.1更新了进行中非主办方取消的已检票全额退款规则。启动旧版本遗留的未冻结批次时，会将占位的0%纠正为100%。相关用例同时涵盖原支付账户、退款重试和离线同步的24小时边界。回归记录见上一级 `evidence/release-1.0.1-regression.json`，独立安装记录见 `evidence/release-1.0.1-install.json`。上一轮性能实测对应1.0.0。

`dist/`生成wheel及源码包；独立环境可安装wheel后使用`python -m ticketing`，将`--config`放在子命令之前。例如：

```powershell
python -m ticketing --config "C:\你的目录\config.local.toml" gui
python -m ticketing serve --port 8765
python -m ticketing maintain
```

`maintain`执行一轮恢复；GUI和`serve`每秒运行维护任务。构建包不含本机密码、密钥、离线缓存和测试临时输入。实际检查结果见上一级`evidence`，旧失败输出保留以解释修正。Git提交和实验报告由本人处理。
