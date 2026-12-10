# AstraOps 工作台

工作台使用 Vue 3、TypeScript 和 Vite。FastAPI 单独运行，提供会话、聊天和工具审批接口。

## 本地开发

需要 Node.js 20.19.x 或 22.12 及以上。先在仓库根目录用已配置的 Python 环境启动后端。通过 PyCharm 启动时，模块为 `uvicorn`，工作目录为仓库根目录，并使用同样的参数。

```powershell
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

缺少 Web 或 DeepSeek 依赖时，先执行 `python -m pip install -e ".[web,deepseek]"`。模型读取仓库根目录的 `.env`，工作区默认是 `workspace/`。可在后端环境中设置 `ASTRAOPS_WEB_WORKSPACE` 指定独立工作区，避免和 CLI 争用同一个工作区锁。

另开一个终端，在仓库根目录运行以下命令。

```powershell
cd frontend
npm ci
npm run dev
```

访问 [工作台](http://127.0.0.1:5173/) 或 [接口文档](http://127.0.0.1:8000/docs)。Vite 代理 `/api/`、`/docs` 和 `/openapi.json` 到后端。若后端使用其他端口，可在 `frontend/.env` 中配置 `ASTRAOPS_BACKEND_URL`，然后重启 Vite。

## 构建和预览

在 `frontend/` 下运行 `npm run build`，构建产物位于 `dist/`。运行 `npm run preview` 后访问 [构建预览](http://127.0.0.1:4173/)。预览使用与开发环境相同的 API 代理。

独立托管构建产物时，静态站点需代理上述接口路径并保留浏览器请求的 Host。聊天流式接口需要关闭代理的响应缓冲。使用 FastAPI 的本机访问配置时，站点和 API 均通过本机 HTTP 访问。

## 源码

- 页面布局和交互入口在 [src/App.vue](src/App.vue)。
- 消息组件在 [src/ChatMessage.vue](src/ChatMessage.vue)，页面样式在 [src/studio.css](src/studio.css)。
- 会话与审批状态在 [src/useStudio.ts](src/useStudio.ts)，请求与类型在 [src/api.ts](src/api.ts)。
- 离线文件控制台可以直接打开 [public/legacy/index.html](public/legacy/index.html)，用于绑定本地 Workspace，查看会话、任务、记忆和调用链。

[接口契约](../backend/API-v0.1.md)
