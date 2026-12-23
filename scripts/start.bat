@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

title 洛克王国：世界 PvP 阵容攻略 & RAG 知识库

REM 兼容从根目录（Release 压缩包）或 scripts/ 目录启动
set "SCRIPT_DIR=%~dp0"
if exist "%SCRIPT_DIR%backend\app\main.py" (
    set "ROOT_DIR=%SCRIPT_DIR%"
) else if exist "%SCRIPT_DIR%..\backend\app\main.py" (
    for %%I in ("%SCRIPT_DIR%..") do set "ROOT_DIR=%%~fI\"
) else (
    echo [错误] 未找到 backend\app\main.py，请确认目录结构完整。
    pause
    exit /b 1
)

if "%PORT%"=="" set "PORT=8000"
if "%HOST%"=="" set "HOST=127.0.0.1"

echo ============================================================
echo   洛克王国：世界 PvP 阵容攻略 ^& RAG 知识库 — 一键启动
echo ============================================================
echo.

REM 1. 检查 Python
set "PY_CMD="
where python >nul 2>&1 && set "PY_CMD=python"
if "%PY_CMD%"=="" (
    where py >nul 2>&1 && set "PY_CMD=py -3"
)
if "%PY_CMD%"=="" (
    echo [错误] 未检测到 Python，请先安装 Python 3.11+（推荐 3.12）：
    echo        https://www.python.org/downloads/
    pause
    exit /b 1
)

for /f "tokens=*" %%V in ('%PY_CMD% --version 2^>^&1') do set "PY_VER=%%V"
echo [1/4] 检测到 %PY_VER%

REM 2. 创建/复用虚拟环境并安装依赖
set "VENV_DIR=%ROOT_DIR%backend\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [2/4] 首次运行：正在创建 Python 虚拟环境...
    %PY_CMD% -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败。
        pause
        exit /b 1
    )
)

set "DEPS_STAMP=%VENV_DIR%\.deps_installed"
if not exist "%DEPS_STAMP%" (
    echo [2/4] 正在安装后端依赖（首次约需 1~3 分钟）...
    "%VENV_PY%" -m pip install --upgrade pip >nul 2>&1
    "%VENV_PY%" -m pip install -r "%ROOT_DIR%backend\requirements.txt"
    if errorlevel 1 (
        echo [提示] 默认 PyPI 安装失败，尝试切换清华镜像重试...
        "%VENV_PY%" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r "%ROOT_DIR%backend\requirements.txt"
        if errorlevel 1 (
            echo [错误] 依赖安装失败，请检查网络或代理设置后重试。
            pause
            exit /b 1
        )
    )
    echo ok > "%DEPS_STAMP%"
) else (
    echo [2/4] 虚拟环境与依赖已就绪
)

REM 3. 准备配置文件 backend/.env
if not exist "%ROOT_DIR%backend\.env" (
    copy /Y "%ROOT_DIR%backend\.env.example" "%ROOT_DIR%backend\.env" >nul
    echo [3/4] 已自动生成 backend\.env（请填写 LLM_API_KEY 后重启以启用 AI 问答）
    echo       默认管理员账号：admin / admin
) else (
    echo [3/4] 已加载配置文件 backend\.env
)

REM 4. 初始化数据库与种子数据（幂等）
set "PYTHONPATH=%ROOT_DIR%backend"
echo [4/4] 检查数据库与图鉴种子数据...
pushd "%ROOT_DIR%backend"
"%VENV_PY%" "%ROOT_DIR%deploy\docker\entrypoint.py"
if errorlevel 1 (
    echo [警告] 初始化脚本返回非零退出码，将继续尝试启动服务...
)

REM 判断是否托管预构建前端
set "OPEN_URL=http://%HOST%:%PORT%"
if exist "%ROOT_DIR%frontend\dist\index.html" (
    set "SERVE_FRONTEND=true"
    set "FRONTEND_DIST=%ROOT_DIR%frontend\dist"
    echo.
    echo [启动] 正在启动完整服务（前端 + 后端）：%OPEN_URL%
) else (
    set "SERVE_FRONTEND=false"
    set "OPEN_URL=http://%HOST%:%PORT%/docs"
    echo.
    echo [提示] 未检测到 frontend\dist\index.html，仅启动后端 API：%OPEN_URL%
    echo        若需完整前端界面，请先在 frontend 目录执行 npm run build，或使用 Release 发行包。
)

echo        按 Ctrl+C 可停止服务
echo.

REM 延迟 2 秒自动打开浏览器
start "" cmd /c "timeout /t 2 /nobreak >nul && start "" "%OPEN_URL%""

"%VENV_PY%" -m uvicorn app.main:app --host %HOST% --port %PORT%
set "EXIT_CODE=%ERRORLEVEL%"
popd

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [错误] 服务异常退出（退出码：%EXIT_CODE%）
    pause
)
exit /b %EXIT_CODE%
