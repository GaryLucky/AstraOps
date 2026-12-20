---
name: group-bot
description: 通过已扫码绑定的个人微信 ClawBot 预览或推送运维摘要，检查微信投递回执。适用于告警推送、日志监控通知和故障反馈。
---

# 个人微信告警

用 `weixin` 将运维摘要发给已绑定的个人微信 ClawBot。仅要求分析时在当前会话回复。消息写明服务名、发现时间、影响、已知证据和下一步检查，避免发送原始日志、凭据或个人信息。多行正文可写入工作区 UTF-8 文本文件。

```text
"{{astra_python}}" "{{builtin_skills}}/group-bot/scripts/group_bot.py" weixin --file alert.txt --dry-run
"{{astra_python}}" "{{builtin_skills}}/group-bot/scripts/group_bot.py" weixin --file alert.txt
```

在 Web 工作台，用户可直接发送 `/weixin` 或「绑定微信机器人」打开扫码卡片。如果未绑定或授权失效，请提示用户发送 `/weixin`，在卡片内完成扫码和验证码确认，再向 ClawBot 单聊发一条消息。不要在聊天消息中索取验证码、令牌或桥接配置，也不要在后台运行交互式绑定脚本。

如果用户需要从微信与 Agent 对话，提示在 `/weixin` 卡片中点「开启微信对话」，再向 ClawBot 发送新的文字。工作台会自动回复绑定账号，在「微信 · ClawBot」保留上下文。请勿用告警脚本重复发送普通对话回复。开启监听后不要同时运行终端 refresh，以免抢占消息。

终端绑定通过独立桥接连接微信 iLink。在项目目录安装 `python -m pip install -e ".[weixin]"`。用户本人在 AstraOps 工作区的终端运行下面的绑定命令，使用微信扫码确认，然后在 ClawBot 单聊发一条消息。绑定与会话信息保存在工作区的 `.agent/weixin-bridge.json`，收件人由扫码账号自动确定。已有绑定时用 `status` 查看本地状态，用 `refresh` 重新等待一条单聊消息。

```text
"{{astra_python}}" "{{builtin_skills}}/group-bot/scripts/weixin_bridge.py" bind
```

preview 表示本地预览。accepted 表示已取得投递回执。微信端如未显示消息，检查 ClawBot 绑定与会话状态。请求超时或回执不明确时先核对手机会话再重试。连续监听与失败队列使用 service-log-monitor。
