# 票遇工程骨架

Python 3.11、Tkinter、SQLAlchemy及MySQL桌面应用工程。当前实现环境诊断、配置检查、只读数据库连通检查及桌面壳；业务实体、报名、支付等在后续批次实现。

## 安装

在本目录打开PowerShell：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m ticketing doctor
```

不需要激活环境，直接指定虚拟环境中的Python。复用本次已验证的依赖版本时，使用以下安装顺序：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m pip install --no-build-isolation --no-deps -e .
```

锁文件固定直接及间接依赖的版本，适用于本次Python 3.11/Windows环境；不包含本机安装路径或密码。

## 本地数据库配置

```powershell
Copy-Item -LiteralPath config.example.toml -Destination config.local.toml
```

在本地文件填写MySQL主机、端口、独立实验库名、用户名和密码。含特殊符号的密码无需手工拼接URL；若密码本身含TOML双引号或反斜线，请按TOML规则使用单引号字面量或转义。配置文件不纳入Git。

已有专用数据库时填现有账号即可。尚未建立时，按[数据库初始化步骤](sql/README.md)准备本地SQL副本并用本机MySQL管理员执行。示例创建ticketing_lab3专用库与127.0.0.1账号，不删除现有库。若专用账号已存在，CREATE USER IF NOT EXISTS不会修改它的密码，沿用原密码或由管理员单独处理。

```powershell
.\.venv\Scripts\python.exe -m ticketing db-check
```

该命令只验证身份并读取数据库名称/服务版本，不创建表。失败返回非零状态，输出不包含密码。未填写账号前，端口可连通也不等于数据库认证已通过。

## 运行桌面入口

```powershell
.\.venv\Scripts\python.exe -m ticketing gui
```

无须数据库配置即可打开界面；“检查数据库连接”会读取本地配置，网络检查在工作线程执行。自动环境验证可使用隐藏窗口冒烟模式：

```powershell
.\.venv\Scripts\python.exe -m ticketing gui --smoke-test
```

当前页面是工程环境验证页，不是已实现的购票系统。

## 检查与构建

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m pylint src/ticketing tests
.\.venv\Scripts\python.exe -m compileall -q src
.\.venv\Scripts\python.exe -m build
```

也可以运行scripts/check.ps1和scripts/build.ps1。构建产物在dist中，包含wheel安装包及源码包；默认不发布到PyPI。wheel安装后可用`ticketing doctor`或`python -m ticketing doctor`验证。数据库配置保留在运行目录，不打包真实密码。

## 结构

```text
src/ticketing/
├── cli.py                 命令行入口
├── application/           用例与诊断
├── domain/                下一批开始实现UML领域实体
├── infrastructure/        本地配置与数据库适配器
└── ui/                    桌面界面
```

数据库表及业务服务还未创建。现有单元测试只验证配置边界、凭证展示和CLI状态，不能据此声称MySQL事务、并发或权限业务已通过。
