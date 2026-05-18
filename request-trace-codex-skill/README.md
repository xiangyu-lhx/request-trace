# request-trace Codex Skill

这是一个可分发的 Codex skill 包，用于追踪 Python/FastAPI 请求的真实运行时调用链，并生成 JSON、HTML、Markdown 报告。

## 包内容

- `skills/request-trace/`：Codex skill 本体。
- `skills/request-trace/scripts/request_trace.py`：可复制到目标项目使用的追踪脚本。
- `prompts/request-trace.md`：可选的 `/request-trace` slash prompt。
- `install.sh`：把 skill 和 prompt 安装到当前用户的 `~/.codex`。

## 安装

在本目录执行：

```bash



  更稳一点，可以这样说：

  请从 GitHub 安装 request-trace 这个 Codex skill：
  https://github.com/xiangyu-lhx/request-trace/tree/main/request-trace-codex-skill

  要求：
  1. clone 仓库
  2. 进入 request-trace-codex-skill 目录
  3. 执行 bash install.sh
  4. 安装到默认的 ~/.codex
  5. 安装完成后检查 SKILL.md、request_trace.py、request-trace.md 是否存在
  6. 告诉我需要重启 Codex 后才能使用


```

安装后重启 Codex 会话，让新 skill/prompt 被重新加载。




## 使用

在 Codex 中输入 `/request-trace`，或直接要求使用 `$request-trace`，并提供：

```text
request: <curl 或 URL/payload/entry>
include: <要捕获的项目模块前缀，例如 src.platform 会派生 capture roots=src>
exclude: 默认（只控制报告展示，不影响真实数据捕获）
output: traces/example
```

`include` 决定实际捕获根；`exclude` 是 report-only，用于报告展示时折叠、弱化或隐藏噪声节点，不会阻止 wrapper 捕获真实 input/output。脚本会在不改业务代码的前提下，额外捕获项目方法返回前的 Python frame 局部变量快照，并写入 `local_snapshots` / `data_story.real_locals`。

如果目标项目没有 `scripts/request_trace.py`，让 Codex 先把 `~/.codex/skills/request-trace/scripts/request_trace.py` 复制到目标项目的 `scripts/request_trace.py`，再执行追踪。

## 依赖

目标项目需要能运行 Python，并安装自身服务所需依赖。追踪脚本会使用 `httpx` 对 ASGI app 发起一次请求；如果项目没有 `httpx`，需要在项目环境中安装。
