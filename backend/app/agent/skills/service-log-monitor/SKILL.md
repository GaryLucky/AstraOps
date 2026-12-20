---
name: service-log-monitor
description: 扫描或持续监听服务的 UTF-8 文本与 JSON 行日志，定位超时、连接失败、内存与磁盘问题、HTTP 5xx 和应用异常，并可向个人微信 ClawBot 推送告警。
---

# 服务日志排查

使用用户指定的日志和服务名。默认游标库位于当前工作区，重复运行会继续读取。可用 `--state 路径` 为另一个监控任务单独保存进度。首次单次扫描从头读取，首次监听从文件末尾开始；需要分析已有记录时加 `--from-start`。

```text
"{{astra_python}}" "{{builtin_skills}}/service-log-monitor/scripts/service_logs.py" app.log --service api
"{{astra_python}}" "{{builtin_skills}}/service-log-monitor/scripts/service_logs.py" app.log --service api --seconds 60
"{{astra_python}}" "{{builtin_skills}}/service-log-monitor/scripts/service_logs.py" app.log --service api --seconds 300 --notify weixin
"{{astra_python}}" "{{builtin_skills}}/service-log-monitor/scripts/service_logs.py" app.log --service api --recent
```

在 Agent 内按用户需要选择监控时间，长于前台命令超时的窗口用 bash 的 run_in_background 并接收后台完成事件。独立运行时用 `--follow` 持续监听，Ctrl+C 停止。容器服务需要可读取的日志文件，如绑定到宿主机的应用日志。写入器须按行换行。

每秒检查新增内容，读取普通文本和 JSON 行的 level、message、status_code 等字段。按一分钟观察窗口汇总同服务同类异常，每组告警每个渠道排队一次。报告里的 hits 是匹配行数，last_seen 是观察时刻（Unix 秒）。evidence / sample 是本地日志摘录；依据服务时间、请求 ID、相邻异常及近期变更核验根因，再向用户说明影响和待验证事项。source_reset 表示文件替换或截断，已从新文件开头继续；两次轮询间从旧文件移走的数据可能需要再查归档。

只有用户指定的渠道才添加 `--notify`。群消息仅含服务、类别、计数和排查建议。本地游标、告警和渠道回执持久化到 SQLite；使用相同状态库和渠道重启可继续投递。网络或限流错误退避重试至多六次，永久错误保留为 failed。修好配置后，在原命令加 `--retry-failed`。平台已收件、进程尚未写回回执时中断可能导致重复投递，可用告警编号核对。
