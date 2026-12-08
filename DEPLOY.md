# 部署手册 · 从 `git clone` 开始

> **起点**：代码已经通过 GitHub 拉到服务器上了（`git clone` 完成）。
> **终点**：浏览器能访问，能登录，能跑五 Agent 攻略研究。
>
> 本手册的所有命令、路径、配置项都对着本项目源码核对过。凡是"必须这么写否则会坏"的地方都标了 **★**。

---

## 0. 先看清一件事：`git clone` 之后你缺什么

这是最容易踩的坑。项目的 `.gitignore` 忽略了 **5 样运行必需的东西**，所以 clone 完**不能直接启动**：

| 缺失的东西 | 为什么缺 | 缺了会怎样 | 本手册第几步补 |
|---|---|---|---|
| `backend/.env` | `.gitignore` 第 43 行 `.env` | 启动会用默认值（admin/admin、无 LLM key），能起但**问答全失败** | 第 4 步 |
| `backend/.venv/` | `.gitignore` 第 2 行 | 没有 Python 依赖，`import fastapi` 直接失败 | 第 3 步 |
| `frontend/node_modules/` | `.gitignore` 第 38 行 | 前端没法构建 | 第 6 步 |
| **`frontend/dist/`** | `.gitignore` 第 39 行 | **Nginx 没有东西可挂**——这是你上一个问题的核心 | 第 6 步 |
| **`backend/data/_scrape_cache/`** | `.gitignore` 第 10 行 | 精灵头像、技能图标 URL 全空（前端显示首字占位块）；爬虫缓存没了 | 第 5 步 |

✅ **好消息**：`backend/data/_seed/`（6.2 MB 的精灵/技能/阵容种子数据）**是进仓库的**，`.gitignore` 里专门写了注释说明"种子数据必须入库"。所以核心领域数据不用你另外找。

✅ **另一个好消息**：`backend/data/*.db` 也被忽略——这意味着 clone 下来是**干净的库**，没有开发环境那 763 条测试问答和 alice/bob/carol 等测试账号。这是对的。

---

## 1. 环境准备

### 1.1 装系统依赖

Ubuntu / Debian：

```bash
sudo apt update
sudo apt install -y python3.12 python3.12-venv python3.12-dev \
                    build-essential git nginx curl sqlite3
```

Rocky / CentOS / Alma：

```bash
sudo dnf install -y python3.12 python3.12-devel gcc gcc-c++ make \
                    git nginx curl sqlite
```

### 1.2 装 Node.js（**必须 ≥ 22.12**）

⚠️ **这条是硬约束**，别用 `apt install nodejs`（Ubuntu 22.04 自带的是 v12/v18，太老）：

- `vite@7.3.6` 的 engines 要求：`^20.19.0 || >=22.12.0`
- `pnpm@11+` 要求 **Node ≥ 22**（pnpm 11 起是纯 ESM，且弃用了 Node 18/20/21）

用 NodeSource 装 22 LTS：

```bash
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt install -y nodejs
node -v     # 期望 v22.x 或更高
```

或用 nvm（不污染系统）：

```bash
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash
source ~/.bashrc
nvm install 22
nvm use 22
node -v
```

### 1.3 启用 pnpm

```bash
sudo corepack enable
corepack prepare pnpm@latest --activate
pnpm -v     # 期望 11.x 或 12.x
```

> **为什么用 corepack 而不是 `npm i -g pnpm`**：corepack 是 Node 官方附带的包管理器版本管理器，
> 不污染全局 npm 目录，且能按项目锁版本。

### 1.4 版本核对

```bash
python3.12 --version    # 需要 ≥ 3.12（见下方说明）
node -v                 # 需要 ≥ 22.12
pnpm -v                 # 需要 ≥ 11
nginx -v
git --version
```

> **为什么 Python 要 3.12 而不是 `pyproject.toml` 写的 3.11**：
> `pyproject.toml` 的 `requires-python = ">=3.11"` 是**代码语法**的下限。
> 但开发环境 `.venv` 里锁定的 `numpy==2.5.3` 元数据要求 `>=3.12`。
> 用 3.11 时 pip 会自动降级 numpy（能跑，但和开发环境不一致，且 langchain 生态可能触发更多降级）。
> **直接用 3.12 最省事。**

---

## 2. 目录规划与专用用户

```bash
sudo useradd -r -m -d /opt/lkwg -s /usr/sbin/nologin lkwg
sudo mkdir -p /opt/lkwg
sudo chown -R lkwg:lkwg /opt/lkwg
```

把 clone 下来的代码放到 `/opt/lkwg`：

```bash
# 假设你 clone 在 ~/LKWG_RAG
sudo rsync -a --exclude='.git' ~/LKWG_RAG/ /opt/lkwg/
sudo chown -R lkwg:lkwg /opt/lkwg
```

> 用 `rsync` 而不是 `cp -r`：`--exclude='.git'` 省掉仓库历史（几十 MB），
> 而且 `-a` 保留权限与时间戳。
>
> 想保留 git 以便日后 `git pull` 更新，就**不要 exclude .git**，
> 但那样 `.git` 的属主也要一起 chown 给 `lkwg`，否则后续 `git pull` 会因权限失败。

最终结构：

```
/opt/lkwg/
├─ backend/
│  ├─ app/                    ← 后端源码（clone 来的）
│  ├─ requirements.txt
│  ├─ .env.example            ← clone 来的，要复制成 .env
│  ├─ data/
│  │  └─ _seed/               ← clone 来的（6.2 MB，必需）
│  │     ├─ pvp_lineups_mit.json
│  │     ├─ sprites_rocom.json
│  │     └─ skills_rocom.csv
│  └─ (之后生成) .venv/ · .env · data/rag.db · data/_scrape_cache/
└─ frontend/
   ├─ src/                    ← clone 来的
   ├─ package.json · pnpm-lock.yaml · vite.config.ts
   └─ (之后生成) node_modules/ · dist/
```

---

## 3. 后端 Python 环境

```bash
cd /opt/lkwg/backend

# venv 用 root 建、再 chown 给 lkwg（直接 sudo -u lkwg 建会因目录写权限失败）
sudo python3.12 -m venv .venv
sudo chown -R lkwg:lkwg .venv

sudo -u lkwg .venv/bin/python -m pip install --upgrade pip
sudo -u lkwg .venv/bin/python -m pip install -r requirements.txt
```

国内网络慢就加镜像：

```bash
sudo -u lkwg .venv/bin/python -m pip install -r requirements.txt \
  -i https://pypi.tuna.tsinghua.edu.cn/simple
```

**验证**（这一步能过，说明依赖齐了）：

```bash
cd /opt/lkwg/backend
sudo -u lkwg .venv/bin/python -c "import app.main; print('import ok')"
```

期望输出 `import ok`。

> 装完大约 1.5 GB。`requirements.txt` 里有 `uvicorn[standard]`，会带 `websockets`/`httptools` 等。
> **不要装** `backend/scripts/` 需要的 `Pillow`——那是视觉探针脚本用的，和线上无关。

---

## 4. 配置 `.env`（**这步不做，问答一定失败**）

```bash
cd /opt/lkwg/backend
sudo -u lkwg cp .env.example .env
sudo chmod 600 .env
sudo -u lkwg nano .env
```

### 4.1 必填项 1/2：对话模型

```ini
LLM_BASE_URL=https://api.deepseek.com
LLM_API_KEY=sk-你的key
LLM_MODEL=deepseek-chat
LLM_TEMPERATURE=0.2
# ★ DeepSeek 不支持 json_schema，必须保持 function_calling
STRUCTURED_OUTPUT_METHOD=function_calling
```

> `STRUCTURED_OUTPUT_METHOD` 写错的症状**极其隐蔽**：图照常跑完，
> 但 Planner 永远只拆一个单元、Researcher 结论变成原文摘要，看起来像"模型能力不行"。
> 换原生 OpenAI 端点才可以改成 `json_schema`。

### 4.2 必填项 2/2：嵌入服务

> ⚠️ **本项目已移除 Ollama 后端**（本次改动）。`EMBEDDING_PROVIDER=ollama` 现在会**直接抛错**，
> 不会静默降级——这是刻意的，避免"检索没有语义意义"被藏起来。
>
> 可选值只剩 `openai`（默认）和 `hash`（伪嵌入，仅用于跑通界面）。
> 本地跑嵌入请用 vLLM / Xinference / TEI 起一个 OpenAI 兼容端点，然后走 `openai` 这条路径。

**方案 A：云端嵌入（推荐，最省事）**

```ini
EMBEDDING_PROVIDER=openai
EMBEDDING_BASE_URL=https://api.openai.com/v1
EMBEDDING_API_KEY=sk-你的key
EMBEDDING_MODEL=text-embedding-3-small
EMBEDDING_DIM=1536
```

国内可选的兼容服务：

| 服务 | `EMBEDDING_BASE_URL` | `EMBEDDING_MODEL` 示例 | `EMBEDDING_DIM` |
|---|---|---|---|
| [硅基流动](https://www.siliconflow.cn/) | `https://api.siliconflow.cn/v1` | `Qwen/Qwen3-Embedding-4B` | 2560 |
| [阿里云百炼](https://help.aliyun.com/zh/model-studio/embedding-and-rerank/) | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `text-embedding-v4` | 1024（可配 768/1024/1536/2048/2560） |

**方案 B：自建嵌入服务（数据不出内网）**

vLLM 起一个嵌入端点：

```bash
# 示例：vLLM 起 bge-m3
pip install vllm
vllm serve BAAI/bge-m3 --task embed --port 8000
```

然后 `.env`：

```ini
EMBEDDING_PROVIDER=openai
EMBEDDING_BASE_URL=http://127.0.0.1:8000/v1
EMBEDDING_API_KEY=dummy
EMBEDDING_MODEL=BAAI/bge-m3
EMBEDDING_DIM=1024
```

**方案 C：先用伪嵌入把界面跑通（不推荐长期用）**

```ini
EMBEDDING_PROVIDER=hash
EMBEDDING_DIM=256
```

> `hash` 是**确定性伪嵌入**：上传/切分/入库/检索/流式渲染的链路全是真的，
> 只有"检索得准不准"是假的。`/system/health` 会标 `degraded`，前端顶部显示黄条。
> 适合"先确认部署链路通不通"，之后必须换掉。

**★ 关于 `EMBEDDING_DIM`**：必须与模型**实际输出维度严格一致**。
写错会在写库时被拒绝（错误信息晦涩）。换模型必须同时改 `EMBEDDING_MODEL` 和 `EMBEDDING_DIM`，
并清空 `document_chunks` 重新入库——旧向量与新模型不可混用。

### 4.3 安全必改项

```ini
# 生成：python3 -c "import secrets;print(secrets.token_urlsafe(48))"
JWT_SECRET=改成随机64位字符串

# 默认 admin/admin 必须换，否则等于没鉴权
ADMIN_USERNAME=admin
ADMIN_PASSWORD=改成强口令
```

> ⚠️ `JWT_SECRET` 留空也能启动，但**每次重启都会随机生成新密钥**，
> 表现为"重启后所有人都要重新登录"，而且日志里只有一条 warning 容易被忽略。生产必须显式设置。
>
> ⚠️ 前端登录页**硬编码**了「默认管理员：admin / admin」提示（`LoginView.vue` 里写死，
> 注释说"改了口令这条就不再显示"——**实际没有这个逻辑**）。已知瑕疵，不影响安全。

### 4.4 数据库与缓存（默认即可）

```ini
# 默认就是 backend/data/rag.db 的绝对路径（config.py 用 BASE_DIR 拼的），不用改
# DATABASE_URL=sqlite:////opt/lkwg/backend/data/rag.db

# 单进程部署留空（走进程内实现，功能不缺，只是不跨进程共享）
REDIS_URL=
```

> **★ 斜杠数量**：SQLAlchemy 的 SQLite 绝对路径是 `sqlite:///` + `/abs/path`，
> 即 **4 个斜杠**（`sqlite:////opt/...`）。写 3 个会变成相对路径，
> 从不同目录启动会在别处凭空建出一个空库**且不报错**。
>
> **什么时候必须配 Redis**：`uvicorn --workers N` 或多副本 ——
> 否则在 A 实例登出的 token，B 实例仍然接受（安全缺口）。

### 4.5 其它建议保持默认

```ini
CHECKPOINT_ENABLED=true          # 攻略模式多轮追问
OBSERVABILITY_ENABLED=true       # 管理后台「观测」页
UPLOAD_MAX_MB=50
TOP_K=4
TAVILY_API_KEY=                  # 联网检索，不填则界面显示「未配置」
```

---

## 5. 初始化数据

### 5.1 导入领域种子数据（必需）

```bash
cd /opt/lkwg/backend
sudo -u lkwg .venv/bin/python -m app.scraper.seed_loader
```

期望输出：

```
{'type_matchup': 361, 'pets': 465, 'skills': 469, 'lineups': 151, 'lineup_members': 906}
```

**这一步会创建 `backend/data/rag.db`**（约 37 MB）。

> 数据来源与许可：`pvp_lineups_mit.json` 来自 MIT 许可的仓库；
> 图鉴数据来自另一个仓库（作者声明禁止商业使用，项目整体按非商业交付）。
> 详见 `backend/app/scraper/seed_loader.py` 的模块注释。

### 5.2 补齐头像与图标 URL（**clone 后必做**）

`_scrape_cache/` 被 gitignore 了，所以 clone 后**没有**头像/图标 URL。
不补的话，前端所有精灵显示成「首字占位块」，技能图标全空。

```bash
cd /opt/lkwg/backend

# 从 BWIKI 同步图片 URL（只存 URL，不下载图片）
sudo -u lkwg .venv/bin/python -c "from app.scraper.images import sync_all; print(sync_all(force=True))"

# 重新导入，把 URL 写进数据库
sudo -u lkwg .venv/bin/python -m app.scraper.seed_loader
```

期望输出类似：

```
{'pet_images': 594, 'skill_icons': 781}
{'type_matchup': 361, 'pets': 465, 'skills': 469, 'lineups': 151, 'lineup_members': 906}
```

验证：

```bash
sudo -u lkwg sqlite3 data/rag.db \
  "select count(*) as pets, sum(image_url != '') as with_img from pets;"
# 期望：465|464
```

> **这一步需要服务器能访问外网**（`wiki.biligame.com`）。
> 纯内网环境会失败——那就跳过，接受占位块；或者在有网的机器上跑完，
> 把 `backend/data/_scrape_cache/*.json` 四个文件传到服务器同路径下。
>
> 头像是**热链** BWIKI 的 `patchwiki.biligame.com`（项目只存 URL 不下载图）。
> 所以即便服务器能抓，**用户浏览器也必须能访问外网**才能看到图。内网环境必然显示占位块。

### 5.3 可选：导入更多阵容（用爬虫缓存）

`_scrape_cache/` 里原本还有 `lineups.json`（BWIKI 187 套）和 `lineups_bilibili.json`（B 站 5 套）。
clone 后这两个也没了。如果你想要更多阵容（从 151 套 → 193 套），有两个办法：

**办法 A：重新爬（慢，会被反爬）**

```bash
# 先小批量试水，确认网络没被拦
sudo -u lkwg .venv/bin/python -m app.scraper.run_scrape --source bwiki --limit 30

# 继续抓（可多次 --resume）
sudo -u lkwg .venv/bin/python -m app.scraper.run_scrape --source bwiki --resume

# 确认抓完整了再写库
sudo -u lkwg .venv/bin/python -m app.scraper.run_scrape --import bwiki
```

**办法 B：从开发机把缓存传上去（推荐）**

在你本地项目根目录下：

```powershell
scp backend\data\_scrape_cache\lineups.json root@YOUR_SERVER:/opt/lkwg/backend/data/_scrape_cache/
scp backend\data\_scrape_cache\lineups_bilibili.json root@YOUR_SERVER:/opt/lkwg/backend/data/_scrape_cache/
```

服务器上：

```bash
sudo chown lkwg:lkwg /opt/lkwg/backend/data/_scrape_cache/*.json
cd /opt/lkwg/backend
sudo -u lkwg .venv/bin/python -m app.scraper.run_scrape --import all
```

期望输出：

```
[bilibili] 新增 5 套，更新 0 套，跳过 0 条。
[bwiki] 新增 37 套，更新 150 套，跳过 0 条。
合计：新增 42 套，更新 150 套。
```

> **不跑这一步也完全能用**，只是阵容从 193 套降到 151 套（少了当赛季的 B 站数据和 BWIKI 补充）。
> 爬虫**默认只抓不写库**（先落 `data/_scrape_cache/`），确认抓完整了再 `--import` —— 半份数据写进库会污染知识库。

---

## 6. 构建前端（**`dist/` 不在仓库里，必须自己构建**）

这是你上一个问题的答案落地的地方：**Nginx 挂的是 `frontend/dist`，而 `dist/` 被 gitignore 了，所以必须构建一次。**

```bash
cd /opt/lkwg/frontend

# 装依赖（--frozen-lockfile 保证和开发环境完全一致的版本）
sudo -u lkwg pnpm install --frozen-lockfile

# 构建
sudo -u lkwg pnpm build-only
```

期望输出（**文件名里的 hash 每次构建都会变**，下面是某次构建的示例）：

```
vite v7.3.6 building for production...
✓ 25 modules transformed.
dist/index.html                     1.49 kB
dist/assets/index-<hash>.css      186.71 kB
dist/assets/index-<hash>.js       165.56 kB
...
✓ built in 3.xx s
```

产物在 `/opt/lkwg/frontend/dist/`，约 0.77 MB / 26 个文件。

验证：

```bash
ls /opt/lkwg/frontend/dist/
# 期望：assets  index.html

ls /opt/lkwg/frontend/dist/assets/ | grep '^index-'
# 期望：index-<hash>.css  index-<hash>.js   （两个文件，hash 每次构建不同）

# ★ 确认 index.html 里引用的是 /assets/ 绝对路径（这决定 Nginx 必须挂在根路径）
grep -o 'src="[^"]*"' /opt/lkwg/frontend/dist/index.html
# 期望：src="/assets/index-<hash>.js"
# 如果看到 src="/src/main.ts" → 说明这是开发版 index.html，构建没成功
```

### 6.1 关于 `pnpm build` vs `pnpm build-only`

| 命令 | 做了什么 | 用哪个 |
|---|---|---|
| `pnpm build` | `vue-tsc --noEmit && vite build` —— 先做**类型检查**再构建 | 开发/CI |
| `pnpm build-only` | 只 `vite build` | **部署推荐**（快，且不会因为类型告警阻断发版） |

### 6.2 可能遇到的问题

**问题 1：`ERR_PNPM_IGNORED_BUILDS` 或 esbuild 安装脚本被拦**

`frontend/pnpm-workspace.yaml` 里已经配了：

```yaml
allowBuilds:
  esbuild: true
```

`allowBuilds` 是 **pnpm 11+ 的语法**（[pnpm 11 发布说明](https://pnpm.io/blog/releases/11.0)）。
用 pnpm 10 会忽略它 → esbuild 二进制没装 → `vite build` 报错。解决：

```bash
pnpm approve-builds      # 交互式批准
# 或直接用 pnpm 11+
```

**问题 2：`frontend/.npmrc` 里的配置被忽略**

项目 `.npmrc` 有 `node-linker=hoisted`、`virtual-store-dir` 等。但从 **pnpm 11 起，`.npmrc` 只认 auth/registry 配置**，
其他设置必须放 `pnpm-workspace.yaml`。在 **Linux 上这些设置本来就不需要**（它们是 Windows 符号链接栈溢出问题的绕法），
所以忽略不影响构建。**不用管。**

**问题 3：内存不够，构建被 OOM kill**

```bash
NODE_OPTIONS="--max-old-space-size=2048" sudo -u lkwg pnpm build-only
```

**问题 4：不想在服务器上装 Node**

在你本地 Windows 上构建好，只传 `dist/`：

```powershell
cd frontend
pnpm build-only
scp -r dist/* root@YOUR_SERVER:/opt/lkwg/frontend/dist/
```

```bash
sudo chown -R lkwg:lkwg /opt/lkwg/frontend/dist
```

> 服务器上就不用装 Node 了，部署链路最短。**发版时这也是最快的方式。**

---

## 7. systemd 托管后端

```bash
sudo nano /etc/systemd/system/lkwg.service
```

```ini
[Unit]
Description=LKWG RAG backend (FastAPI + LangGraph)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=lkwg
Group=lkwg
WorkingDirectory=/opt/lkwg/backend
Environment="PYTHONUNBUFFERED=1"

# ★ 单 worker：SQLite + 进程内缓存的前提。
#   要多 worker 必须先配 REDIS_URL 并切 PostgreSQL。
ExecStart=/opt/lkwg/backend/.venv/bin/python -m uvicorn app.main:app \
    --host 127.0.0.1 --port 8000 --workers 1 \
    --proxy-headers --forwarded-allow-ips=127.0.0.1

Restart=always
RestartSec=3
# 优雅关闭：lifespan 会排空可观测性队列，别一上来就 KILL
TimeoutStopSec=20
KillSignal=SIGTERM

StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now lkwg
sudo systemctl status lkwg
```

看启动日志：

```bash
sudo journalctl -u lkwg -n 50 --no-pager
```

**期望看到的日志**：

```
INFO ... 可观测性写入器已启动（队列容量 2000）
INFO ... checkpointer 就绪：/opt/lkwg/backend/data/checkpoints.db
INFO ... 嵌入模型预热完成（x.xxs）        ← 或者"预热失败"的 warning
INFO ... Uvicorn running on http://127.0.0.1:8000
```

**启动时会打的警告，逐条解释**：

| 日志 | 含义 | 要不要处理 |
|---|---|---|
| `Redis 未配置（REDIS_URL 为空），使用进程内缓存` | 单进程部署正常 | 不用 |
| `管理员口令仍是默认值 admin` | 没改 `.env` 的 `ADMIN_PASSWORD` | **必须改** |
| `JWT_SECRET 未配置，已自动生成随机密钥` | 没设 `JWT_SECRET` | **必须设**，否则重启后全员掉线 |
| `嵌入模型预热失败（不影响启动...）` | 嵌入服务连不上 | 去查第 4.2 步的配置 |

> **不要加 `--reload`**：那是开发用的，会多起一个文件监听进程，生产上行为不可控。

---

## 8. Nginx 配置

### 8.1 写配置

```bash
sudo nano /etc/nginx/sites-available/lkwg
```

```nginx
upstream lkwg_backend {
    server 127.0.0.1:8000;
    keepalive 32;
}

server {
    listen 80;
    listen [::]:80;
    server_name rag.example.com;          # ← 改成你的域名或服务器 IP

    # ★ 上传上限。Nginx 默认 1MB，而应用允许 UPLOAD_MAX_MB=50。
    #   不设的话传稍大的 PDF/DOCX 会 413，前端只显示"上传失败"，排查方向完全错。
    client_max_body_size 60m;

    # ★ 这里就是「Nginx 挂载哪个目录」的答案
    root /opt/lkwg/frontend/dist;
    index index.html;

    gzip on;
    gzip_min_length 1024;
    gzip_comp_level 5;
    gzip_vary on;
    # ★ 刻意不包含 text/event-stream：SSE 不能被 gzip 缓冲
    gzip_types text/plain text/css application/javascript application/json
               application/xml image/svg+xml;

    # 静态资源（文件名带 hash，可长缓存）
    # 只用 expires，不要再 add_header Cache-Control —— 两者会产出同名响应头
    location /assets/ {
        try_files $uri =404;
        expires 1y;
        access_log off;
    }

    # index.html 不缓存：否则发版后用户仍拿旧 index.html，引用已删除的 hash 资源 → 白屏
    location = /index.html {
        add_header Cache-Control "no-cache, no-store, must-revalidate";
    }

    # 后端 API（含 SSE）
    location /api/ {
        proxy_pass http://lkwg_backend;
        proxy_http_version 1.1;

        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        # ★ 必须传：后端登录限流按「用户名 + X-Forwarded-For 最左值」计数。
        #   不传的话所有人被算成同一个 IP，一个人输错 5 次全员被锁 5 分钟。
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection        "";

        # ★ SSE 关键：不缓冲，否则"逐字输出"变成"一次性吐出"
        #   后端自己也发了 X-Accel-Buffering: no，这里是双保险
        proxy_buffering off;
        proxy_cache off;
        proxy_request_buffering off;

        # ★ 攻略模式一次研究要 1~3 分钟（五 Agent + 复核回环），默认 60s 会 504
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
        proxy_connect_timeout 10s;
    }

    # ★ SPA 路由回退（必须有）：前端用 createWebHistory()，
    #   刷新 /strategy 这类路径必须回退到 index.html，否则 404
    location / {
        try_files $uri $uri/ /index.html;
    }
}
```

### 8.2 启用

```bash
sudo ln -s /etc/nginx/sites-available/lkwg /etc/nginx/sites-enabled/lkwg
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t                    # 语法检查，必须通过
sudo systemctl reload nginx
```

### 8.3 为什么每一条都不能少

| 配置 | 漏了会怎样 |
|---|---|
| `root .../frontend/dist` | 挂到 `frontend/` 根目录 → 返回开发版 `index.html`，它引 `/src/main.ts`，浏览器白屏 + 404 |
| `try_files ... /index.html` | 刷新 `/strategy`、`/chat`、`/admin/*` 全部 404 |
| `client_max_body_size 60m` | 传稍大文档 → **413**，前端只显示"上传失败" |
| `proxy_buffering off` | SSE 不流式，用户盯着空白等几十秒然后一次性出现 |
| `proxy_read_timeout 600s` | 攻略研究跑一半被 **504** 掐断 |
| `X-Forwarded-For` | 登录限流把全站当一个 IP，**一人输错 5 次全员被锁 5 分钟** |
| `index.html` 不缓存 | 发版后用户白屏，硬刷新才好 |
| `location /assets/` 长缓存 | 每次访问重新下载 187 KB CSS + 165 KB JS（不致命，但慢） |

### 8.4 权限检查（挂载失败的常见原因）

```bash
sudo -u www-data ls /opt/lkwg/frontend/dist/index.html
```

如果报 Permission denied：

```bash
sudo chmod 755 /opt/lkwg /opt/lkwg/frontend /opt/lkwg/frontend/dist
```

> Nginx 以 `www-data`（Debian/Ubuntu）或 `nginx`（Rocky）运行，必须能**穿过** `/opt/lkwg` 读到 `dist/`。
> 如果 `/opt/lkwg` 是 `750 lkwg:lkwg`，Nginx 会直接 **403**。

---

## 9. HTTPS（强烈建议）

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d rag.example.com
```

certbot 会自动改 server 块，加 443 监听和 80→443 跳转。SSE 走 HTTPS 无需额外配置。

> 没有域名、只用 IP 访问：跳过这步，直接用 `http://服务器IP`。
> 但注意登录页会提示"不安全"，且 JWT 在明文 HTTP 上传输有被截获风险。**内网测试可接受，对外必须上 HTTPS。**

---

## 10. 防火墙

```bash
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw deny 8000/tcp        # 后端绝不对外
sudo ufw enable
```

验证 8000 只监听本机：

```bash
ss -lntp | grep 8000
# 期望：127.0.0.1:8000    （不是 0.0.0.0:8000）
```

---

## 11. 验收清单

按顺序跑，每步都要过。

### 11.1 后端直连（绕过 Nginx）

```bash
# 免登录接口，确认后端活着
curl -s http://127.0.0.1:8000/api/v1/public/showcase | head -c 200
# 期望：{"code":200,"msg":"success","data":[{"name":"...

# 接口文档（后端直连可见）
curl -sI http://127.0.0.1:8000/docs | head -1
# 期望：HTTP/1.1 200 OK
```

### 11.2 经 Nginx

```bash
# 前端首页
curl -sI http://rag.example.com/ | head -3
# 期望：HTTP/1.1 200 OK

# ★ SPA 回退（这条最能说明配置对不对）
curl -s http://rag.example.com/strategy | grep -o '<title>[^<]*</title>'
# 期望：<title>洛克王国：世界 · PvP 阵容攻略</title>
# 如果是 404 → try_files 配错了

# 静态资源（文件名取实际构建出来的那个）
JS=$(ls /opt/lkwg/frontend/dist/assets/ | grep '^index-.*\.js$')
curl -sI "http://rag.example.com/assets/$JS" | head -5
# 期望：200 + Cache-Control: max-age=31536000

# API 代理
curl -s http://rag.example.com/api/v1/public/showcase | head -c 120
# 期望：{"code":200,...
```

### 11.3 登录 + 健康检查

浏览器打开 `http://rag.example.com` → 用 `.env` 里的 `ADMIN_USERNAME` / `ADMIN_PASSWORD` 登录。

进「管理后台 → 观测」，页面能出数据 = 鉴权、DB、埋点全通。

再查健康状态：

```bash
TOKEN=$(curl -s -X POST http://rag.example.com/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"你的口令"}' \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['access_token'])")

curl -s http://rag.example.com/api/v1/system/health \
  -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

期望：

```json
{
  "code": 200,
  "data": {
    "status": "ok",
    "postgres": {"ok": true, "detail": "连接正常"},
    "embedding": {"ok": true, "provider": "openai", "detail": "openai-compatible · ..."},
    "llm": {"ok": true, "detail": "已配置 LLM_API_KEY"},
    "redis": {"ok": true, "configured": false, "detail": "未配置 REDIS_URL，使用进程内缓存..."}
  }
}
```

`status` 不是 `"ok"` 时前端顶部会出现黄条并写明原因。

### 11.4 SSE 流式（最关键的一条）

```bash
curl -N -X POST http://rag.example.com/api/v1/chat/chat \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"question":"属性克制是怎么算的","session_id":"deploy-test","stream":true}'
```

期望看到 `data: {"type":"agent_status",...}` 一帧一帧**陆续**出现，
然后 `data: {"type":"delta",...}` 逐字流出，最后 `data: {"type":"done",...}`。

**如果是憋了几秒后一次性全出来 → `proxy_buffering off` 没生效。**

### 11.5 上传与嵌入

进「知识库」→ 上传一份 `.md` 或 `.pdf` → 状态变 `success`，切片数 > 0。
再进「对话」问一个该文档里的问题，能看到引用卡片。

> 失败最常见原因：嵌入服务连不上 / `EMBEDDING_DIM` 不匹配。

### 11.6 攻略模式（验证 LangGraph + Checkpointer）

进「阵容与攻略」→ 切到「攻略研究」→ 输入问题 → 看五个 Agent 卡片依次亮起。

跑完后追问一句「那换成水系呢」，如果它能引用上一轮结论 → Checkpointer 正常工作。

---

## 12. 常见坑

### 12.1 首屏白屏，控制台报 `/src/main.ts` 404
**原因**：Nginx root 指到了 `frontend/` 而不是 `frontend/dist/`。
**修**：`root /opt/lkwg/frontend/dist;`

### 12.2 首页正常，刷新 `/strategy` 就 404
**原因**：缺 SPA 回退。
**修**：`location / { try_files $uri $uri/ /index.html; }`

### 12.3 `frontend/dist` 目录不存在
**原因**：`dist/` 被 gitignore，clone 后没有。
**修**：跑第 6 步 `pnpm install && pnpm build-only`。

### 12.4 上传文件报 413
**原因**：`client_max_body_size` 默认 1MB。
**修**：设成 `60m`。

### 12.5 回答不流式，等很久才一次性出现
**原因**：Nginx 缓冲了 SSE。
**修**：`proxy_buffering off;`

### 12.6 攻略研究跑一半 504
**原因**：`proxy_read_timeout` 默认 60s，五 Agent 一轮 1~3 分钟。
**修**：`proxy_read_timeout 600s;`

### 12.7 一个人登录失败，全员被锁
**原因**：没传 `X-Forwarded-For`。
**修**：`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`

### 12.8 精灵头像全是首字占位块
**原因**：`_scrape_cache/` 被 gitignore，clone 后没有头像 URL。
**修**：跑第 5.2 步 `sync_all(force=True)` + 重新 seed。
**注意**：头像是**热链** BWIKI，需要**用户浏览器**能访问外网。内网环境必然显示占位块。

### 12.9 `/system/health` 显示 `degraded`
按 `detail` 排查：

| 现象 | 原因 |
|---|---|
| `embedding.ok=false` | 嵌入服务连不上 / 模型名或维度不对 |
| `embedding.provider=hash` | 用了伪嵌入，改 `EMBEDDING_PROVIDER=openai` |
| `llm.ok=false` | `LLM_API_KEY` 没填 |
| `redis.ok=false` | 配了 `REDIS_URL` 但连不上（会降级，不影响功能） |

### 12.10 启动报 `不支持的 EMBEDDING_PROVIDER='ollama'`
**原因**：`.env` 里还是老配置。本次改动移除了 Ollama 后端。
**修**：改成 `EMBEDDING_PROVIDER=openai`，并配 `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` / `EMBEDDING_DIM`。
本地想跑嵌入 → 用 vLLM / Xinference / TEI 起 OpenAI 兼容端点。

### 12.11 换嵌入模型后检索全乱 / 写库报维度错误
**原因**：`EMBEDDING_DIM` 和模型实际输出不一致，或旧切片还是旧模型的向量。
**修**：改对 `EMBEDDING_DIM` → 清空 `document_chunks` → 重新上传所有文档。

### 12.12 攻略模式追问读不到上文
**原因**：`CHECKPOINT_ENABLED=false`，或 `data/checkpoints.db` 所在目录不可写。
**说明**：换 PostgreSQL 后 `SqliteSaver` 不可用，会退化成 `InMemorySaver`
（同进程内有效，**重启后丢**），日志里有 warning。

### 12.13 发版后用户白屏，硬刷新才好
**原因**：`index.html` 被缓存，引用了已删除的 hash 资源。
**修**：`location = /index.html { add_header Cache-Control "no-cache, no-store, must-revalidate"; }`

### 12.14 多 worker 后登录状态诡异（A 实例登出 B 实例仍认）
**原因**：`--workers N` + 没配 Redis → 令牌吊销名单不跨进程。
**修**：保持 `--workers 1`，或配 `REDIS_URL`（同时建议切 PostgreSQL）。

### 12.15 pnpm install 报 `ERR_PNPM_IGNORED_BUILDS`
**原因**：pnpm 版本 < 11，不认 `allowBuilds` 语法。
**修**：升级到 pnpm 11+，或 `pnpm approve-builds` 交互式批准。

---

## 13. 运维

### 13.1 日志

```bash
sudo journalctl -u lkwg -f                    # 实时
sudo journalctl -u lkwg --since "1 hour ago"  # 最近一小时
sudo journalctl -u lkwg -p warning            # 只看警告以上
sudo journalctl -u nginx -f                   # Nginx 日志
```

### 13.2 备份

必须一起备份的 4 样：

```bash
sudo apt install -y sqlite3

sudo -u lkwg mkdir -p /var/backups/lkwg
sudo bash -c '
  set -e
  BACKUP=/var/backups/lkwg/$(date +%F)
  mkdir -p "$BACKUP"
  cd /opt/lkwg/backend/data
  # ★ 用 .backup，不要直接 cp：WAL 模式下裸拷贝可能拿到不一致的快照
  sqlite3 rag.db         ".backup $BACKUP/rag.db"
  sqlite3 checkpoints.db ".backup $BACKUP/checkpoints.db"
  tar -czf "$BACKUP/raw_documents.tar.gz" raw_documents 2>/dev/null || true
  cp /opt/lkwg/backend/.env "$BACKUP/env.backup"
  chown -R lkwg:lkwg "$BACKUP"
  chmod 600 "$BACKUP"/*
'
```

> 数据量参考（开发环境实测）：`rag.db` 37 MB、`checkpoints.db` 1.5 MB（+3.9 MB WAL）。
> 长期运行后 `checkpoints.db` 会涨，靠 `CHECKPOINT_MAX_THREADS=500` 自动裁剪。

**恢复**：

```bash
sudo systemctl stop lkwg
sudo -u lkwg cp /var/backups/lkwg/2026-10-03/rag.db /opt/lkwg/backend/data/rag.db
sudo -u lkwg cp /var/backups/lkwg/2026-10-03/checkpoints.db /opt/lkwg/backend/data/checkpoints.db
# 顺手清掉旧 WAL/SHM，否则会和新库文件对不上
sudo -u lkwg rm -f /opt/lkwg/backend/data/*.db-wal /opt/lkwg/backend/data/*.db-shm
sudo systemctl start lkwg
```

### 13.3 更新代码（`git pull` 流程）

```bash
cd /opt/lkwg
sudo -u lkwg git pull

# 后端依赖有变才需要
sudo -u lkwg backend/.venv/bin/python -m pip install -r backend/requirements.txt

# 前端有变才需要重新构建
cd frontend && sudo -u lkwg pnpm install --frozen-lockfile && sudo -u lkwg pnpm build-only

sudo systemctl restart lkwg
sudo journalctl -u lkwg -n 30
```

> 数据库 schema 变更**不需要手工迁移**：`app/main.py` 启动时调 `init_db()`，
> 它会 `create_all` 并给已存在的表补新增列（见 `db/session.py` 的 `_ADDED_COLUMNS`）。

### 13.4 只更新前端（最快）

```powershell
# Windows 上构建好，只传 dist
cd frontend
pnpm build-only
scp -r dist/* root@YOUR_SERVER:/opt/lkwg/frontend/dist/
```

```bash
sudo chown -R lkwg:lkwg /opt/lkwg/frontend/dist
# 静态文件不需要 restart / reload
```

### 13.5 更新游戏数据（可选）

```bash
cd /opt/lkwg/backend

# 方式一：用现成缓存重新导入（不联网）
sudo -u lkwg .venv/bin/python -m app.scraper.run_scrape --import all

# 方式二：重新爬（联网，注意反爬）
sudo -u lkwg .venv/bin/python -m app.scraper.run_scrape --source bwiki --limit 30
sudo -u lkwg .venv/bin/python -m app.scraper.run_scrape --source bwiki --resume
sudo -u lkwg .venv/bin/python -m app.scraper.run_scrape --import bwiki
```

---

## 14. 一页速查

```bash
# ── 挂载目录（你上个问题的答案）
/opt/lkwg/frontend/dist          # ← Nginx root

# ── 关键 Nginx 指令
root /opt/lkwg/frontend/dist;
client_max_body_size 60m;
location /api/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_buffering off;                          # SSE 流式
    proxy_read_timeout 600s;                      # 攻略模式 1~3 分钟
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;   # 登录限流
}
location / { try_files $uri $uri/ /index.html; }  # SPA 回退

# ── 首次部署（按顺序）
cd /opt/lkwg/backend
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env                 # 填 LLM key + 嵌入服务 + 改 admin 口令
.venv/bin/python -m app.scraper.seed_loader       # 必需：领域数据
.venv/bin/python -c "from app.scraper.images import sync_all; print(sync_all(force=True))"
.venv/bin/python -m app.scraper.seed_loader       # 再跑一次，写入头像 URL

cd /opt/lkwg/frontend
pnpm install --frozen-lockfile && pnpm build-only  # 必需：dist/ 不在仓库里

sudo systemctl enable --now lkwg
sudo systemctl reload nginx

# ── 服务
sudo systemctl {start|stop|restart|status} lkwg
sudo journalctl -u lkwg -f

# ── 健康检查（需 token）
GET /api/v1/system/health

# ── 硬约束
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1   # 单 worker（除非配 Redis + PostgreSQL）
EMBEDDING_PROVIDER=openai                                       # 没有 ollama 了
```
