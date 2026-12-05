# 初始化本机MySQL

当前脚本只建立实验三专用库和账号，尚不建立业务表。数据库名及账号默认均为`ticketing_lab3`，连接地址使用`127.0.0.1`。

## 1. 准备本地副本

在`lab3/code`目录打开PowerShell：

```powershell
Copy-Item -LiteralPath sql/bootstrap.example.sql -Destination sql/bootstrap.local.sql
Copy-Item -LiteralPath config.example.toml -Destination config.local.toml
```

如已创建本地副本，直接编辑已有文件，避免覆盖已填写的配置。在`bootstrap.local.sql`的`IDENTIFIED BY`后填写专用账号的新密码，并在`config.local.toml`填写同一密码。SQL字符串中的单引号需写成两个单引号；TOML按其字符串规则填写。两个本地文件均被Git忽略，不将实际密码填入示例文件。

## 2. 用本机管理员执行

在上述目录运行，`--password`会在本机提示输入MySQL管理员密码，命令中不填写密码：

```powershell
& 'C:\Program Files\MySQL\MySQL Server 8.0\bin\mysql.exe' --host=127.0.0.1 --port=3306 --user=root --password --default-character-set=utf8mb4
```

如本机管理员账号不是`root`，替换该用户名。在出现`mysql>`后依次输入：

```sql
SOURCE sql/bootstrap.local.sql;
SHOW GRANTS FOR 'ticketing_lab3'@'127.0.0.1';
EXIT;
```

脚本不删除现有数据。账号若已存在，`CREATE USER IF NOT EXISTS`会保留原密码；此时配置应使用原有专用账号密码，或由管理员另行修改。不要将业务应用配置为管理员账号。

## 3. 验证应用账号

回到PowerShell：

```powershell
.\.venv\Scripts\python.exe -m ticketing db-check
```

预期输出`"ok": true`、MySQL版本和`ticketing_lab3`库名，退出码为0。只有在自己的机器上实际得到该结果后，才记录数据库认证通过；端口可访问本身不能证明账号认证通过。本工程的阶段核验记录保存在`lab3/evidence/`。


## 4. 初始化或升级业务结构

库与账号准备完成后，空专用库执行`python -m ticketing schema-init`、`python -m ticketing init-security`；已有revision=1～3结构执行`schema-upgrade`、`init-security`。请使用工程虚拟环境中的Python。

当前revision=4，共40张表。`schema-status`只读检查；升级保留旧表及数据、追加新表和历史版本记录。未知结构或摘要不匹配会拒绝覆盖，不能通过删除版本标记或重建已有业务表绕过检查。

001_foundation.sql、002_booking_full.sql、003_workflows_full.sql和004_complete_full.sql分别保留各版本的完整DDL，供字段和约束审查；它们不是增量迁移脚本。日常使用带版本核验的应用命令，避免手工逐段执行完整DDL。私有密钥须与数据库指纹对应，不能用示例文件替代。
