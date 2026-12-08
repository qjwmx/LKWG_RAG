# 洛克王国：世界 · PvP 阵容攻略 & RAG 知识库

> 基于 **LangGraph 五 Agent 编排**、**BM25 + 向量 RRF 混合检索** 与 **结构化领域 SQL 精确反查** 的《洛克王国：世界》PvP 阵容攻略与机制问答系统。

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688.svg)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-Multi--Agent-FF6F00.svg)](https://langchain-ai.github.io/langgraph/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1.svg)](https://www.postgresql.org/)
[![Vue](https://img.shields.io/badge/Vue-3.5-42b883.svg)](https://vuejs.org/)
[![TailwindCSS](https://img.shields.io/badge/Tailwind-4.x-38bdf8.svg)](https://tailwindcss.com/)
[![daisyUI](https://img.shields.io/badge/daisyUI-5.x-5a0ef8.svg)](https://daisyui.com/)

> ⚠️ **数据口径声明**：阵容数据来自社区玩家投稿，**不代表对局使用率或版本强度排名**。系统只会基于投稿与属性克制给出搭配思路，并在界面与提示词中明确标注。

---

## 核心特性

### 1. 双轨检索 + 进阶 RAG 流水线
- **结构化精确反查 + 非结构化混合检索并存**：
  - 「哪些阵容包含寂灭骨龙？」「某精灵种族值/技能威力是多少？」走 PostgreSQL / SQLite 索引精确查询；
  - 「什么阵容克制水系？」「双属性克制倍率怎么算？」走向量 + 词法混合检索；
  - **对话融合领域 SQL**：机制问答页会自动探测问题中的精灵名、技能名与属性克制意图，直接注入精确图鉴与 19×19 克制矩阵事实。
- **混合检索与精排**：内存预归一化 `float32` 矩阵缓存 + 中英文 BM25 倒排索引 + **RRF 融合** + 两阶段元数据回表 + 可选兼容 `/rerank` 精排（fail-open 降级）。
- **高质量切分与上下文增强**：
  - **标题上下文切分（Header-Prefix Contextual Chunking）**：按 Markdown 标题层级自动注入 `[文档：xxx | 章节：A > B]` 前缀，零额外 Token 成本；
  - **邻域窗口扩展（Small-to-Big）**：命中核心切片后单次 SQL 回表拼入前后相邻切片（`chunk_index ± 1`），防止跨段截断；
  - **条件式多轮指代改写**：仅在多轮追问含指代/省略时改写为独立检索词，首轮与独立问句零额外延迟。
- **快速问答 / 深度研究双模式**：
  - **快速问答**：单次混合检索直出正文（仅 1 次流式 LLM 调用，低延迟低成本）；
  - **深度研究**：`Planner → Researcher(×N 并行扇出) → Analyst → Writer → Reviewer` 五 Agent 闭环，支持证据不足回检索、表达问题回重写与超限软护栏。

### 2. 工程与安全特性
- **PostgreSQL 16 + SQLite 双引擎支持**：内置 `docker-compose.yml` 与全量迁移脚本 `scripts/migrate_sqlite_to_pg.py`。
- **权限可见性下推到 SQL**：公共库与用户私有库在数据库 `WHERE` 层严格隔离，缓存键包含 `(requester, include_all, corpus_version)`；文档按 `(scope, owner, file_hash)` 作用域去重。
- **文档异步上传与分批嵌入**：支持 `async_mode=true` 后台解析切分（前端自动轮询状态），嵌入自动按 `EMBEDDING_BATCH_SIZE` 分批并带 429/5xx 指数退避重试。
- **可选增强**：Redis（令牌吊销 / 登录限流 / 向量与检索缓存）、Tavily 联网检索（显式开关 + 三道提示注入防线）、管理员专属轻量可观测性面板。

### 3. Apple / Notion / Perplexity 极简风前端
- **居中胶囊导航 + 全局 `Ctrl + K` 快捷命令面板**：任意页面秒搜 465 只精灵直达阵容、切换页面与明暗主题（`lofi` / `business`）。
- **精灵主视觉 Hero 卡 & 阵容详情联动 AI**：选中精灵置顶展示六维条形图与特性，支持阵容卡一键复制阵容码、详情页一键发起 AI 弱点与替补分析。
- **Perplexity 风格阅读体验**：一体化悬浮指令框、参考来源横排置顶卡片、点击引用定位高亮原文片段。

---

## 架构概览

```mermaid
flowchart LR
    U[用户提问 / 选精灵] --> R{模式路由}
    R -->|阵容查询| SQL[(PostgreSQL / SQLite\npets · skills · lineups)]
    R -->|机制问答 · 快速| Q1[条件指代改写 + 领域SQL探测] --> H[BM25 + 向量 RRF\n+ 可选 Rerank + 邻域扩展] --> W1[Writer 流式直出]
    R -->|深度研究 · 五Agent| P[Planner 拆解] --> RE[Researcher ×N 并行取证] --> A[Analyst 交叉验证] --> W2[Writer 撰写] --> RV[Reviewer 复核回环]
    RV -->|证据不足| RE
    RV -->|表达待改| W2
    RV -->|通过 / 超限放行| OUT[SSE 流式输出 & 落库]
```

### 技术栈

| 层 | 选型 |
| --- | --- |
| **前端** | Vue 3 (`<script setup>`) · TypeScript · Vite 7 · Pinia · Tailwind CSS 4 · DaisyUI 5 |
| **后端** | FastAPI · LangChain · LangGraph · SQLAlchemy 2.0 · Pydantic v2 · PyJWT |
| **数据库** | PostgreSQL 16（`psycopg3`，推荐） / SQLite（WAL，开箱即用） |
| **缓存（可选）** | Redis 7（未配置自动降级为进程内实现） |
| **模型接口** | 任意 OpenAI 兼容 Chat / Embeddings / Rerank 端点（DeepSeek、百炼、硅基流动、vLLM 等） |

---

## 快速开始

需要 **Python ≥ 3.11**、**Node ≥ 20**（使用 PostgreSQL 时另需 **Docker**）。

### 1. 启动 PostgreSQL（推荐；也可跳过直接使用默认 SQLite）

```bash
docker compose up -d
```

默认连接串（在 `backend/.env` 中配置）：
```env
DATABASE_URL=postgresql+psycopg://ragkb:ragkb_password@127.0.0.1:5432/ragkb
```

### 2. 启动后端

```bash
cd backend

# 创建虚拟环境并安装依赖
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt         # Windows
# source .venv/bin/activate && pip install -r requirements.txt  # macOS / Linux

# 生成配置文件（按需填写 LLM_API_KEY、EMBEDDING_* 与 DATABASE_URL）
cp .env.example .env

# 导入领域种子数据（精灵图鉴 / 技能 / 属性克制 / 阵容）
.venv/Scripts/python -m app.scraper.seed_loader

# 启动 API 服务
.venv/Scripts/python -m uvicorn app.main:app --reload --port 8000
```

启动后访问交互式文档：http://127.0.0.1:8000/docs

### 3. 启动前端

```bash
cd frontend
npm install   # 或 pnpm install
npm run dev
```

打开浏览器访问：http://localhost:5173/

- **默认管理员账号**：用户名 `admin` / 密码 `admin`（**对外提供服务前请务必在 `backend/.env` 中修改**）。

---

## 关键环境变量（`backend/.env`）

完整说明见 [backend/.env.example](backend/.env.example)，常用项如下：

```env
# 数据库（留空默认使用 SQLite）
DATABASE_URL=postgresql+psycopg://ragkb:ragkb_password@127.0.0.1:5432/ragkb

# 对话模型（OpenAI 兼容，默认 DeepSeek）
LLM_BASE_URL=https://api.deepseek.com
LLM_API_KEY=your-api-key
LLM_MODEL=deepseek-chat
STRUCTURED_OUTPUT_METHOD=function_calling

# 嵌入模型（OpenAI 兼容；无外部服务可临时设为 EMBEDDING_PROVIDER=hash）
EMBEDDING_PROVIDER=openai
EMBEDDING_BASE_URL=https://api.siliconflow.cn/v1
EMBEDDING_API_KEY=your-embedding-key
EMBEDDING_MODEL=BAAI/bge-m3
EMBEDDING_DIM=1024
EMBEDDING_BATCH_SIZE=16

# 混合检索与可选精排
HYBRID_SEARCH_ENABLED=true
RERANK_API_URL=
RERANK_API_KEY=
RERANK_MODEL=

# 安全与可选扩展
JWT_SECRET=请替换为随机长密钥
CORS_ALLOW_ORIGINS=*
REDIS_URL=
TAVILY_API_KEY=
```

---

## 常用运维与测试命令

```bash
# 后端全量测试（269 条用例，不依赖外网与外部服务）
cd backend
python -m pytest -q

# 将已有 SQLite 数据全量迁移到 PostgreSQL
python -m scripts.migrate_sqlite_to_pg --truncate \
  --source sqlite:///./data/rag.db \
  --target postgresql+psycopg://ragkb:ragkb_password@127.0.0.1:5432/ragkb

# 前端类型检查与生产构建
cd frontend
npm run type-check
npm run build
```

部署说明（Nginx 反向代理 / HTTPS / Systemd / 多实例注意事项）请参阅 [DEPLOY.md](DEPLOY.md)，工程架构与开发约束请参阅 [AGENTS.md](AGENTS.md)。

---

## 数据来源与版权声明

- **PvP 阵容种子**：来自 [justeHe/roco-battle-simulator](https://github.com/justeHe/roco-battle-simulator)（MIT 许可），另内置 BWIKI 与 B 站专栏阵容码爬虫用于按需更新当赛季数据。
- **精灵与技能图鉴**：来自 [AofeiLi-code/rocom-data](https://github.com/AofeiLi-code/rocom-data)（原仓库声明**禁止商业使用**），头像与技能图标热链自 BWIKI（CC BY-NC-SA 4.0）。
- **免责声明**：《洛克王国：世界》游戏素材及相关权利归腾讯 / 魔方工作室及社区贡献者所有。**本项目仅供学习与非商业交流使用**，如需商用请自行替换相关数据并取得授权。
