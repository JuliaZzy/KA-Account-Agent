@echo off
rem 项目命令均在 Docker Compose 中执行。启动桌面、API、测试和评测的命令见 README.md。
rem 桌面地址 http://localhost:5173 ，API 文档 http://127.0.0.1:8000/docs
setlocal DisableDelayedExpansion
cd /d "%~dp0"

where docker >nul 2>&1
if errorlevel 1 (
  echo Docker is not installed ^(or not on PATH^). Install Docker Desktop, then retry.
  exit /b 1
)
docker info >nul 2>&1
if errorlevel 1 (
  echo Docker is not running. Start Docker Desktop, then retry.
  exit /b 1
)

set "CMD=%~1"
if "%CMD%"=="" set "CMD=ui"
if /i "%CMD%"=="ui"   goto :ui
if /i "%CMD%"=="web"  goto :ui
if /i "%CMD%"=="up"   goto :ui
if /i "%CMD%"=="api"  goto :api
if /i "%CMD%"=="kill" goto :down
if /i "%CMD%"=="stop" goto :down
if /i "%CMD%"=="down" goto :down
if /i "%CMD%"=="build" ( docker compose build %2 %3 %4 & exit /b )
if /i "%CMD%"=="db"   goto :db
if /i "%CMD%"=="catalog" ( docker compose run --rm api python scripts/build_catalog.py %2 %3 %4 & exit /b )
if /i "%CMD%"=="test" goto :forward
if /i "%CMD%"=="test-web" goto :forward
if /i "%CMD%"=="check-web" ( docker compose run --rm --no-deps frontend npm run build %2 %3 %4 & exit /b )
if /i "%CMD%"=="lint" ( docker compose run --rm --no-deps api python -m ruff check backend tests scripts eval & exit /b )
if /i "%CMD%"=="py" goto :forward
echo Unknown command: %CMD%   (use: ui api kill db catalog test test-web check-web lint py build)
exit /b 1

:forward
rem 保留子命令之后的完整参数串，避免截断长命令或拆开 core,dev 等分组参数。
set "ARGS="
if [%2]==[] goto :execute
set ARGS=%*
set ARGS=%ARGS:* =%

:execute
if /i "%CMD%"=="test" goto :test
if /i "%CMD%"=="test-web" goto :testweb
docker compose run --rm api python %ARGS%
exit /b
:test
docker compose run --rm api python -m pytest -q %ARGS%
exit /b
:testweb
docker compose run --rm --no-deps frontend npm test %ARGS%
exit /b

:needenv
if not exist "%~dp0.env" (
  echo No .env — copy .env.example to .env and fill in the model key.
  echo   copy .env.example .env
  exit /b 1
)
exit /b 0

:ui
call :needenv
if errorlevel 1 exit /b 1
docker compose up %2 %3 %4
exit /b

:api
call :needenv
if errorlevel 1 exit /b 1
docker compose up postgres redis milvus api worker child-worker title-worker sweeper %2 %3 %4
exit /b

:down
docker compose down %2 %3 %4
exit /b

:db
docker compose up -d postgres
docker compose exec postgres pg_isready -U ka_account -d ka_account
exit /b
