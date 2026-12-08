# AGENTS.md — 洛克王国：世界 PvP 阵容攻略 & RAG 知识库

本文件为 AI 编码助手与贡献者提供项目架构、常用命令与不可破坏的工程约束。

## 1. 项目结构

- `backend/` — FastAPI + SQLAlchemy 2.0 + LangChain / LangGraph 后端
  - `app/db/`：`models.py`（用户、文档、切片、问答日志、反馈）、`domain_models.py`（精灵、技能、属性克制、阵容、成员）、`session.py`（SQLite WAL + 跨方言补列）
  - `app/services/`：
    - `vector_store.py`：内存归一化矩阵缓存 + 中英文 BM25 + 向量 RRF 混合检索 + 两阶段回表 + 可选 `/rerank` 精排
    - `agent_common.py`：五 Agent 公共 Schema、模型工厂与流式文本提取
    - `rag_graph.py`：对话模式流水线（支持 `fast_mode` 单次混合检索直出 与 五 Agent 深度研究）
    - `strategy_graph.py`：攻略研究五 Agent 流水线（带 `SqliteSaver` Checkpointer 多轮记忆）
    - `documents.py`：`prepare_ingest` / `complete_ingest`（支持 `async_mode=true` 后台异步入库）与 `(scope, owner, file_hash)` 作用域去重
    - `embeddings.py`：OpenAI 兼容分批嵌入（`EMBEDDING_BATCH_SIZE`）+ 429/5xx 指数退避重试
    - `roco_store.py`：精灵/技能/阵容精确 SQL 反查（`stats_total` / `stats_spd` 索引列，兼容 SQLite 与 PostgreSQL）
  - `tests/`：pytest 全量测试（不依赖外网与外部服务，使用 `fakeredis` + `hash` 伪嵌入）
- `frontend/` — Vue 3 + TypeScript + Vite 7 + Pinia + Tailwind CSS 4 + DaisyUI 5（Apple / Notion / Perplexity 极简风）
  - `src/views/`：`StrategyView.vue`、`ChatView.vue`、`KnowledgeView.vue`、`LoginView.vue`、`admin/*`
  - `src/components/layout/`：`AppShell.vue`、`CommandPalette.vue`（全局 `Ctrl+K`）
  - `src/composables/useMarkdown.ts`：`markdown-it` + 按需注册的 `highlight.js/lib/core` + `DOMPurify`

## 2. 常用命令

```powershell
# 后端启动（Windows，推荐本机 Python 3.12）
cd backend
$env:PYTHONPATH = "$PWD;$PWD\.venv\Lib\site-packages"
python -m uvicorn app.main:app --reload --port 8000

# 后端全量测试
python -m pytest -q

# 前端开发与类型检查
cd frontend
npm run dev
npm run type-check
npm run build
```

## 3. 核心工程约束（修改前必读）

1. **权限可见性下推到 SQL**：`vector_store.py` 与 `storage.py` 严禁“先取 top-k 再应用层过滤”，所有可见范围与分类条件必须在 SQL `WHERE` 中生效；缓存键必须包含 `requester` / `include_all` / `corpus_version`。
2. **文档去重按作用域隔离**：唯一约束为 `(scope, owner, file_hash)`，避免不同用户上传相同文件时互相覆盖或泄露元数据。
3. **五 Agent 工程护栏**：
   - Planner / Analyst / Reviewer 的结构化输出必须带 `tags=["nostream"]` 且使用可配置的 `STRUCTURED_OUTPUT_METHOD`（默认 `function_calling` 兼容 DeepSeek）；
   - 流式消费必须取 `values` 终态快照，不能只靠累加 `updates`。
4. **前端视觉与对比度红线**：
   - 自定义可覆盖类必须使用 Tailwind 4 `@utility`（禁止裸 CSS 压过工具类）；
   - 彩色混色统一使用 `color-mix(in oklab, ...)`（禁止 `in oklch` 绕经品红）；
   - 内容区文字必须落在 `.surface` / `.surface-elevated` / `.glass-chrome` 上，禁止裸字压壁纸；
   - 语义色文字使用 `.ink-error` / `.ink-success` / `.ink-warning` / `.ink-info`。
5. **数据口径**：阵容数据来自玩家投稿，**不代表对局使用率或强度排名**，提示词与界面文案均须保留该声明。
