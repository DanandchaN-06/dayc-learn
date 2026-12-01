# 精通 · DAYC Learn

「精通」是 DAYC 的 AI 学习工具。可以围绕一个知识点或整章创建学习任务，导入课件，逐问学习、练习例题，并把整理结果存入个人笔记库。仓库包含 FastAPI 后端、前端资源、SQLite 存储及练习簿联动。

## 本地运行

需要 Python 3.11 或更高版本。在仓库根目录执行以下命令。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export DAYC_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
export DAYC_AUTH_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export DAYC_COOKIE_SECURE=0
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Windows PowerShell 用下面的命令启动。

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
$env:DAYC_PASSWORD = .venv/Scripts/python.exe -c "import secrets; print(secrets.token_urlsafe(24))"
$env:DAYC_AUTH_SECRET = .venv/Scripts/python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
$env:DAYC_COOKIE_SECURE = '0'
.venv/Scripts/python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
```

打开 [精通](http://127.0.0.1:8000/learn/)，用户名留空，以 `DAYC_PASSWORD` 登录。首次启动会创建 `owner` 账号。请在启动服务前保存生成的密码，后续启动使用同一密码和签名密钥。使用 AI 功能前，在 `/learn/settings` 配置自己的模型接口和 API Key。

| 配置 | 用途 |
| --- | --- |
| `DAYC_PASSWORD` | 首次初始化管理员使用的密码，12–200 字符 |
| `DAYC_AUTH_SECRET` | 会话签名密钥，至少 32 字符 |
| `DAYC_DATA` | 数据库、加密密钥和上传文件目录，默认 `data/` |
| `DAYC_COOKIE_SECURE` | HTTPS Cookie，默认开启。本地 HTTP 测试设为 `0` |
| `DAYC_ORIGIN` | 练习簿的同源请求地址，默认 `http://127.0.0.1:8000` |

部署时请持久化 `DAYC_DATA`。使用 HTTPS 时，启用默认的安全 Cookie，并把 `DAYC_ORIGIN` 设为实际访问的协议、域名和端口。

## 测试

```bash
python -m pip install pytest httpx
python -m pytest tests -q
```

仓库随附 KaTeX、PDF.js 和 [DAYC Notes](https://github.com/DanandchaN-06/dayc-notes) 的浏览器资源。各组件的许可文件位于 `web/static` 对应目录。`notes-module.lock.json` 记录笔记组件版本及其发布包的校验值。
