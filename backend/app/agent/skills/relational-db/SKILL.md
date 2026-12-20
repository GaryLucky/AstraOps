---
name: relational-db
description: 连接已配置的 MySQL、PostgreSQL 或 SQLite，查看表和字段，执行用户的 SQL 或把连续的中文问题转为只读 SQL，按真实结果分析数据库。
---

# 关系型数据库分析

同一会话沿用用户选定的连接名。默认连接名为 default。命名连接例如 reporting，在每条命令追加 `--profile reporting`。每次调用独立建立只读连接，跨轮可以沿用表、筛选条件和时间范围。临时表及会话变量无法跨命令保留。

```text
"{{astra_python}}" "{{builtin_skills}}/relational-db/scripts/relational_db.py" tables
"{{astra_python}}" "{{builtin_skills}}/relational-db/scripts/relational_db.py" describe --table orders
"{{astra_python}}" "{{builtin_skills}}/relational-db/scripts/relational_db.py" query --file analysis.sql --limit 50
```

- 用户给出 SQL 时，按配置方言执行其单条查询。复杂 SQL 或带引号的文本通过 write_file 放入工作区的 UTF-8 SQL 文件。自然语言提问时先查表和字段，再写查询。PostgreSQL 跨 schema 用 `describe --schema sales --table orders`，SQL 中限定模式名。
- 追问「按地区再拆开」时，继承上轮口径，执行新的聚合 SQL。展示实际执行的 SQL、列含义和结果。结果带 `truncated: true` 表示展示受限，总数应使用 COUNT 或单独聚合查询。
- 登录配置由运行 AstraOps 的环境提供。默认前缀 `ASTRAOPS_DB_`，命名连接 reporting 为 `ASTRAOPS_DB_REPORTING_`。ENGINE、NAME 指定引擎和库，服务型数据库还需 HOST、PORT、USER、PASSWORD。SQLite 的 NAME 为已有数据库文件的绝对路径。Docker 数据库使用宿主机映射端口。账户应仅有目标业务表的读取权限；远程 MySQL 或 PostgreSQL 可配置 SSL_CA 验证服务器证书。
- 安装数据库依赖使用项目环境中的 `python -m pip install -e ".[database]"`。缺少配置时告诉用户缺少的变量名，凭据由用户在环境中填写。只读取本次分析需要的列，不在对话中展示连接口令。查询超时或无结果时说明实际状态。
