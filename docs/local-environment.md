# 本地 Conda 环境

在仓库根目录创建环境（已创建时直接激活）：

```sh
conda env create -f environment.yml
conda activate AstraOps
cd frontend
npm ci
cd ..
```

环境包含 Python 3.12、Node.js 22、npm，以及后端 Web、DeepSeek、OpenAI、Anthropic 和测试依赖。前端依赖按 `frontend/package-lock.json` 安装到 `frontend/node_modules`。

后端读取仓库根目录的 `.env`。首次使用可从 `.env.example` 复制并填写模型密钥。前端默认将 API 请求代理到 `http://127.0.0.1:8000`；需要其他地址时，在 `frontend/.env` 中设置 `ASTRAOPS_BACKEND_URL`。

启动后端，在仓库根目录执行：

```sh
conda activate AstraOps
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

另开终端，在仓库根目录启动前端：

```sh
conda activate AstraOps
cd frontend
npm run dev
```

工作台：<http://127.0.0.1:5173/>；接口文档：<http://127.0.0.1:8000/docs>。

验证环境：

```sh
python -m pip check
LANGSMITH_TRACING=false python -m pytest -q
cd frontend
npm run build
```
