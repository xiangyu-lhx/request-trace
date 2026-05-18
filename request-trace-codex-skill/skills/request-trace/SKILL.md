---
name: request-trace
description: 当用户想要追踪、检查、可视化或文档化 Python 项目中某个请求的真实运行时调用链时使用，尤其适用于 FastAPI/async 服务。该技能要求先与用户交互确认请求信息、项目捕获根、报告展示 exclude 和输出目录，再构建或使用低风险请求追踪工具，捕获同步/异步方法调用，并输出 JSON、HTML、Markdown 调用链报告。
---

# Request Trace 请求调用链追踪

当用户要求分析某个请求的真实执行路径、打印真实调用链、可视化方法调用、检查 API 请求流转、追踪接口、生成运行时调用树时，使用本技能。

目标是低风险捕获单次请求在项目内部的真实调用链和请求数据。除方法边界 `input/output/error` 外，脚本必须在不修改业务代码的前提下尽量捕获 Python frame 返回前的局部变量快照，帮助用户看到方法内部真实中间数据。执行前必须先确认请求、项目捕获根和输出位置，不能直接全 Python 进程无差别 patch。

所有面向用户的沟通、确认问题、报告摘要和错误说明必须使用中文。代码中的命令参数、JSON 字段名、Python 标识符可以保持英文。

## 执行前必须确认

在真正执行 trace 之前，必须先拿到以下信息：

1. 请求信息：
   - curl 文本或 curl 文件路径；或
   - URL、HTTP method、headers、payload；或
   - 直接入口函数，例如 `src.runtime.api.example_api.run_http`。
2. 用户想捕获的项目模块前缀，也就是 include；工具可从 `src.platform` 派生出 `src` 作为 capture roots，用于捕获同一次请求里的完整项目调用链。
3. 用户想在报告展示中折叠、弱化或隐藏的模块前缀，也就是 exclude 列表；exclude 只影响报告展示清晰度，不影响真实 input/output 捕获。
4. 输出目录；如果用户没有指定，使用 `traces/request-trace-<时间戳>`。

除非用户已经明确给出这些信息，否则必须先暂停并询问。不要擅自执行 trace。

推荐询问格式：

```text
为了避免无差别 patch 影响运行，我需要先确认 4 项信息：

1. 请求：请粘贴 curl，或提供 URL/method/payload，或提供入口函数。
2. include：你想从哪些项目模块前缀开始捕获？例如 `src.platform` 会派生为项目捕获根 `src`。
3. exclude：报告展示时是否使用默认折叠/弱化模块？如需调整请给出列表。
4. output：输出目录是否有指定？

默认报告展示 exclude：
- fastapi
- starlette
- pydantic
- google
- google.adk
- google.genai
- asyncio
- typing
- dataclasses
- logging
- loguru
- structlog
- src.platform.observability.logging
- site-packages
- tests

你可以直接回复：
request: <curl 或 URL/payload/entry>
include: src.runtime.api,src.business,src.platform.recipe
exclude: 默认
output: traces/ai-summary
```

如果用户只提供 include，没有提供 exclude，则使用默认 exclude，但要在执行前说明“将使用默认报告展示 exclude；exclude 不影响真实数据捕获”。

如果用户说“include 默认”，先检查项目结构并提出建议 include/capture roots，再让用户确认一次，不要直接执行。

如果用户要求 patch 全项目，必须提醒风险，并建议改成项目包名前缀 capture roots。

## 默认报告展示 exclude

默认报告展示 exclude：

```text
fastapi
starlette
pydantic
google
google.adk
google.genai
asyncio
typing
dataclasses
logging
loguru
structlog
src.platform.observability.logging
site-packages
tests
```

这些模块默认只在报告展示中作为折叠、弱化或隐藏候选，不会阻止 wrapper 捕获真实 input/output。

日志方法必须默认跳过，避免报告被无业务含义的 `logger.info/debug/warning/error/exception/critical` 调用淹没。即使日志方法所在模块命中了 include/capture roots，也不能 patch 或输出日志方法节点。

## 推荐 include / capture roots

如果用户不知道该捕获什么模块，先检查项目结构，然后建议项目包名前缀。

常见 Python/FastAPI 项目建议：

```text
src.runtime
src.business
src.platform
```

更精细建议：

```text
src.runtime.api
src.business
src.platform.recipe
src.platform.template_invocation
src.platform.memory
src.platform.session_recall
src.platform.agent
src.platform.llm
src.platform.model_selection
```

必须向用户说明：include 会决定项目捕获根；capture roots 越大，trace 越完整，但噪声和风险也越高。exclude 只控制报告展示，不控制捕获。

## 核心产物

为单次请求生成追踪报告：

- `request_trace.json`：机器可读调用树
- `request_trace.html`：可展开/折叠的可视化报告
- `request_trace.md`：面向人阅读的方法调用链
- 可选：`request_trace_errors.log`，记录 patch 或执行过程中的部分失败

本技能可以自带 `scripts/request_trace.py`。如果目标项目已经有维护过的 `scripts/request_trace.py`，优先使用项目内脚本；如果没有，先把技能目录中的 `scripts/request_trace.py` 复制到目标项目的 `scripts/request_trace.py` 后再执行。不要在没有脚本的情况下临时重写大段 tracing 代码。

如果很多方法没有生成真实数据处理图，报告完成后必须在 HTML/Markdown 顶部用红色加粗告警告诉用户：

- 为什么没有获取到完整数据：例如真实处理在 capture roots 外、数据只存在于第三方库/C 扩展内部、返回值或局部变量不可安全序列化、字段过大被截断。不能再把 exclude 写成数据没捕获的原因，因为 exclude 不限制捕获。
- 用户应该怎么改：例如扩大 include / capture roots 到真实业务转换模块、让关键方法入参/返回值/局部变量尽量是可序列化对象、把关键转换拆成有清晰变量名的小方法；普通 Python 项目函数的返回前 locals 应由 skill 自动捕获，不需要改业务代码加 probe。

每个方法节点至少包含：

```json
{
  "name": "Class.method",
  "module": "src.example.module",
  "type": "entry | normal | complex | leaf",
  "call_index": 1,
  "parent_call_index": null,
  "description": {
    "summary": "这个方法在本次请求中的作用。",
    "data_handling": [
      "它读取、校验、转换、补全、路由、持久化或返回了哪些关键数据。"
    ],
    "why": [
      "为什么需要这些处理，例如适配下游接口、构造业务上下文、隔离异常、统一响应格式。"
    ],
    "input_fields": ["req.content"],
    "output_fields": ["response.data.summary"],
    "child_call_purposes": [
      {
        "child": "Other.method",
        "purpose": "调用该子方法是为了取得依赖服务、转换数据、执行业务动作或落库。"
      }
    ],
    "side_effects": [
      "可能的副作用，例如写文件、写数据库、发起网络请求、修改 session/runtime state。"
    ],
    "evidence": [
      "说明依据，例如 docstring、函数名、参数名、返回字段、源码 AST、真实子调用、异常信息。"
    ],
    "confidence": "high | medium | low"
  },
  "data_story": {
    "plain_summary": "用最直白的话说明这个方法在干嘛。",
    "real_input": [
      {
        "path": "input.req.content",
        "value": "本次请求真实捕获到的值，敏感字段脱敏，长文本可截断并标注"
      }
    ],
    "real_locals": [
      {
        "path": "locals.some_intermediate_value",
        "value": "当前方法返回前 frame.f_locals 中真实捕获到的局部变量值"
      }
    ],
    "transform_steps": [
      {
        "step": 1,
        "action": "读取真实输入字段",
        "from": "input.req.content",
        "to": "child.input.input_text",
        "real_value": "真实捕获到的字段值或截断值",
        "why": "用小白能懂的话解释为什么要这样处理",
        "evidence": "runtime_input | runtime_output | error"
      }
    ],
    "diagram": [
      {
        "from": "input.req.content",
        "to": "child.input.input_text",
        "label": "把用户会议内容交给下游处理"
      }
    ],
    "real_output": [
      {
        "path": "output.summary",
        "value": "本次请求真实捕获到的输出值"
      }
    ],
    "plain_terms": [
      {
        "term": "recipe",
        "meaning": "一套预先配置好的处理流程"
      }
    ],
    "limitations": [
      "如果本次 trace 没捕获到真实值，必须明确说明，不能模拟数据"
    ]
  },
  "logic_story": {
    "plain_summary": "按源码顺序说明：代码每一步想做什么，本次请求里对应真实数据是什么。",
    "code_runtime_steps": [
      {
        "step": 1,
        "code_logic": "源码这一步的逻辑目的",
        "source": "对应源码语句，短句展示即可",
        "runtime_evidence": [
          {
            "path": "locals.service_name",
            "value": "ai_summary"
          }
        ],
        "plain_explanation": "把源码逻辑和本次真实数据合起来讲清楚，不要只说调用了某方法。"
      }
    ],
    "data_points_used": []
  },
  "input": {},
  "output": {},
  "started_at": "monotonic 或 ISO 时间，可选但推荐",
  "duration_ms": 0,
  "children": [],
  "field_flow": [],
  "error": null
}
```

`description` 是结构化说明，必须写进 JSON，并在 HTML/Markdown 中以自然语言展示。说明必须基于运行时捕获、函数签名、模块名、类名、函数名、docstring、源码 AST、入参/出参字段、字段流和真实子调用推断；不能编造源码中没有依据的业务结论。无法确定时要明确写“无法从本次 trace 判断”，并降低 `confidence`。

`data_story` 是面向小白读者的真实数据解释，必须写进 JSON，并在 HTML/Markdown 的每个方法详情中优先展示。`data_story` 只能使用本次 trace 真实捕获到的 `input`、`output`、`error`、`local_snapshots` / `real_locals`。`real_locals` 来自当前方法返回前的 Python frame 局部变量快照，是不改业务代码时观察方法内部数据的主要依据。`field_flow` 和子调用入参/出参只能作为“调用间数据交接”的旁证，不能画进“数据处理图”，也不能用来冒充当前方法内部的数据处理。禁止使用模拟数据、假设数据或“例如”。如果某个字段未被捕获，必须写“本次 trace 未捕获到该字段”，不能补猜。

`logic_story` 是“代码逻辑 + 本次运行数据”的解释，必须写进 JSON，并在 HTML/Markdown 中放在真实输入/输出表之前。生成规则：

- 先从源码 AST 里按函数体顺序抽取主要语句，例如赋值、分支、循环、try、return、上下文管理和动作调用。
- 每一步都要解释“这句代码在逻辑上想完成什么”，再匹配本次 trace 捕获到的 `input`、`real_locals`、`output`、`error` 中的真实字段和值。
- 如果源码步骤里出现的变量名能在 `real_locals` 中找到，必须展示真实值。
- 如果源码步骤没有匹配到运行数据，要明确写“本次 trace 没在 input/locals/output 里找到同名字段”，不能编造。
- 禁止把 `logic_story` 写成“调用 A、调用 B、调用 C”。方法名只能作为定位实现的辅助信息，主句必须解释数据、变量、判断、返回值或异常处理的业务含义。
- 小白读者应该能看懂：这段代码先拿什么数据，然后放到什么变量里，经过什么判断或构造，最后返回什么或产生什么影响。

`call_index` 表示方法在本次请求中进入 wrapper 的全局递增顺序。`parent_call_index` 表示当前节点所属父调用；根节点为 `null`。报告输出必须使用 `call_index` 保留真实调用先后。

## 安全原则

不要盲目 patch 整个 Python 进程。

只 patch 用户确认过的项目捕获根。include 用于派生 capture roots；exclude 不参与 patch 判断，只参与报告展示。wrapper 必须原样返回原函数结果；如果原函数抛错，必须重新抛出原异常。

patch 失败只记录 warning，不应中断请求执行。工具失败不能破坏主服务运行。

## 运行时设计要求

必须使用 `ContextVar`，不要使用全局可变调用栈，避免 FastAPI async 并发请求互相串链路。

必须启用“不改业务代码的数据捕获”：

- wrapper 捕获每个方法边界的真实 `input`、`output`、`error`。
- 请求执行期间安装 Python trace callback，只对本次请求、capture roots 内、被 wrapper 关联到的 Python 函数 frame 生效。
- 在函数 `call`、每次 `line`、`return`、`exception` 事件读取 `frame.f_locals`，安全序列化后写入节点的 `local_snapshots`，并提炼到 `data_story.real_locals`。
- trace callback 只用于采集每行局部变量快照，不修改业务函数、不吞异常、不改变返回值。
- 对 async 方法也要尽量捕获 frame locals；如果协程切换、C 扩展或第三方内部逻辑导致只能拿到部分快照，报告必须如实说明。
- 仍然不能承诺捕获 C 扩展、第三方库内部、不可序列化对象内部的所有字节；但项目内普通 Python 方法的请求数据应尽量通过 `input/output/error/local_snapshots` 保留下来。

必须同时支持：

- 普通同步函数
- `async def` 协程函数

使用：

```python
inspect.iscoroutinefunction(func)
```

分别创建同步 wrapper 和异步 wrapper。

避免重复 patch。被包装过的函数加私有标记，例如：

```python
__request_trace_wrapped__ = True
```

使用 `functools.wraps` 保留原函数元信息。

## Patch 规则

允许 patch：

- 模块级函数
- 实例方法
- `classmethod`
- `staticmethod`

跳过：

- `property`
- 内建函数
- C 扩展函数
- 框架内部私有对象
- 日志模块、日志 API 和日志封装方法
- 无法安全重新赋值的对象
- 已经包装过的函数
- 不在 include 派生出的 capture roots 内的函数
- 日志方法和明确无业务含义的 tracing/report 写入函数

日志方法跳过规则：

- 跳过 `logging`、`loguru`、`structlog` 等日志库方法。
- 跳过项目内日志封装模块，例如 `src.platform.observability.logging`，除非用户明确要求追踪日志系统本身。
- 跳过名称明显表示日志动作的方法或函数，例如 `log`、`debug`、`info`、`warning`、`warn`、`error`、`exception`、`critical`、`setup_logging`、`configure_logging`、`get_logger`。
- 跳过只包装日志调用的方法，例如函数体主要是 `logger.info(...)`、`logger.exception(...)`、`logging.getLogger(...)`、`setup_logging(...)` 的工具函数。
- 如果一个业务方法内部夹带一两行日志，但还执行了请求转换、服务调用、模型构造、状态更新等业务逻辑，不要因为它含有日志调用就跳过整个业务方法；只需要确保日志调用本身不作为子节点出现在 trace 中。
- patch warning、执行错误和最终报告摘要仍可写日志文件或终端，但这些日志写入动作不能进入调用树。

## 入口选择

至少支持以下入口模式之一：

1. 指定路由路径：

```bash
--route /api/example/run
```

2. 指定完整函数名：

```bash
--entry src.runtime.api.example_api.run_http
```

3. 指定 HTTP 请求：

```bash
--url http://127.0.0.1:8000/api/example/run
--method POST
--json-file payload.json
```

4. 指定 curl 文件：

```bash
--curl-file request.curl
```

当用户想看“真实请求链路”时，优先使用 HTTP/curl 模式，经过正在运行的服务。

只有在启动完整服务困难或没必要时，才使用直接函数入口模式。

## 安全序列化

不要直接 dump 原始对象。

实现 `safe_serialize(value)`：

- Pydantic model：使用 `model_dump(mode="json")`
- dataclass：使用 `dataclasses.asdict`
- dict/list/tuple：递归序列化
- 字符串：长文本截断
- bytes：只显示长度
- Request/session/model/db/runner 等运行时对象：只显示类型和少量安全字段
- Exception：显示异常类名和异常信息
- 未知对象：显示截断后的 `repr`

敏感字段必须脱敏，字段名大小写不敏感：

```text
token
api_key
secret
password
authorization
cookie
credential
```

## 方法类型判定

执行结束后再判定方法类型：

- `entry`：用户指定入口方法
- `leaf`：没有子调用的节点
- `complex`：方法内部逻辑复杂
- `normal`：默认普通方法

复杂方法优先通过 AST 静态分析判断。源码可用时，满足以下任意条件即可标记为复杂：

- 包含 `if`、`for`、`while`、`try`、`match`
- 语句数超过阈值，例如 20
- 方法内有多段逻辑，但很少或没有子方法调用
- 包含多个 `await` 或函数调用表达式

如果无法获取源码，不要强行标记复杂，默认保持 `normal`。

## 调用顺序

报告必须按请求真实调用顺序输出。

实现要求：

- wrapper 进入时立即分配全局递增 `call_index`，不要在函数返回后再补排序号。
- 父节点的 `children` 必须按子方法进入时间追加，保留原始调用顺序。
- 多个根节点也必须按进入时间排列。
- JSON 必须额外输出 `timeline` 扁平数组，数组按 `call_index` 从小到大展示每个节点的全局进入顺序，包含 `call_index`、`parent_call_index`、`module`、`name`、`type`、`duration_ms`、`summary`、`has_error`。
- HTML 必须以“调用链路图”为主入口，按父子层级清晰展示方法；同时可以折叠展示“按调用顺序”辅助视图。Markdown 必须在调用树前输出“按调用顺序”章节，逐条展示 `#call_index module.name`、类型、耗时和 parent。
- 调用树用于展示父子层级，必须保持原始 `children` 追加顺序；生成报告时禁止为了美观或聚合而按模块名、类名、方法名、耗时、类型、复杂度、异常状态重排调用树节点。
- 可以在每个节点显示 `call_index`，方便读者核对调用先后。
- 对 async 并发场景，`ContextVar` 负责隔离请求调用栈；同一请求内如果存在并发任务，使用 wrapper 进入时的单调递增 `call_index` 表示实际捕获顺序。此时深度优先调用树可能不等于全局进入顺序，必须以 `timeline` / “按调用顺序”章节为准，并在报告说明中标注这是运行时捕获顺序。
- 方法类型判定、字段流推断、复杂度分析、description 生成都只能补充节点信息，不能改变节点顺序。

## 方法说明生成

报告不能只给方法名、入参和出参。每个方法节点都必须生成面向阅读者的结构化说明，回答三个问题：

1. 这个方法在本次请求里负责什么？
2. 它对数据做了哪些处理？
3. 它为什么要做这些处理？

说明生成规则：

- 每个方法详情必须以真实数据为中心，而不是以调用链为中心。解释顺序固定为：一句话说人话、代码逻辑 + 本次运行数据、它拿到的真实数据、返回前局部变量快照、它一步一步怎么处理数据、数据处理图、它交出的真实结果或真实异常、内部词解释、依据。
- `真实数据` 必须来自本次请求运行时捕获的当前方法自己的 `input`、`output`、`error`。禁止展示模拟数据、示例数据、假设数据；禁止用“例如输入是...”这类表述替代真实值。
- `数据处理图` 只能画当前方法内部“真实输入 -> 真实输出/真实异常”的数据变化边界，不能画父方法到子方法、当前方法到子方法、子调用参数传递、调用顺序或调用链路。`field_flow` 只能作为调用间字段传递证据放在原始数据或旁证里，不能进入数据处理图。
- 即使当前方法同时捕获到了真实输入和真实输出，也不能自动画一条“输入 -> 输出”的线。只有能证明某个真实输入值出现在当前方法输出/异常中，或能证明某个输出字段由某个输入字段转换而来，才允许画图；否则只展示真实输入/输出表，并写“未捕获到可证明的字段级数据处理关系”。
- `type`、`repr`、`module`、`class`、`qualname` 这类运行时对象元信息不能作为数据处理图的核心节点；它们只能放在真实输入/输出表或原始节点数据里。数据处理图应优先使用业务字段、配置字段、用户输入字段、返回字段或真实异常字段。
- 如果真实值太长，可以截断，但必须标注“真实值已截断”；敏感字段仍按脱敏规则处理。截断后的内容仍然必须来自真实捕获值。
- 如果本次 trace 没捕获到某个方法的真实输入或真实输出，必须明确写“本次 trace 未捕获到真实输入/输出”，不能根据函数名编造值。
- “它怎么处理”必须拆成步骤，每一步都说明：读取了哪个真实字段、变成了哪个字段或对象、真实值是什么、为什么要这么做、依据来自哪里。没有数据转换时要直说“这个方法没有改数据，只是查找/转发/返回对象”。
- 复杂方法只有在本次 trace 捕获到当前方法自己的真实输入和真实输出/异常时才生成数据处理图。图可以是文本/HTML 图，但节点和边必须来自当前方法自己的真实输入、真实输出或真实异常；如果只捕获到调用关系或子调用参数，必须显示“本方法没有捕获到同一方法内的真实输入到真实输出变化”，不能画虚构流程。
- 内部概念必须用小白能懂的话解释，例如 `facade` 解释为“统一入口”、`recipe` 解释为“一套预先配置好的处理流程”、`session` 解释为“这次用户会话的记录本”。解释概念时不要引入更多内部术语。
- 禁止把说明写成“调用 A、调用 B、调用 C”的流水账。可以引用方法名定位实现，但主句必须解释源码语句的逻辑目的、运行时变量的真实值、业务数据在发生什么变化。
- 优先使用函数或类的 docstring 作为高置信依据，但必须结合本次真实入参、出参和子调用，不能只照抄 docstring。
- 结合函数名和常见动词推断动作类型，例如 `build/make/create` 表示构造数据，`get/resolve/load` 表示查找或解析依赖，`validate/parse/unwrap` 表示校验或转换输入，`run/execute/invoke` 表示执行业务流程，`save/write/store/record` 表示持久化或记录副作用，`close/shutdown` 表示释放资源。
- 结合参数名、返回字段和字段流说明数据如何流动。例如 `req.content -> RecipeExecutionRequest.input_text` 应描述为“把用户输入内容转成 recipe 执行入参”。
- 结合真实子调用说明业务推进过程，但不要把“它怎么处理”写成机械调用清单。可以在说明里附带 `#call_index 方法名` 方便跳转，但句子主语必须是业务动作，例如“解析当前路由对应的 ai_summary 业务服务，供后续会议总结使用”，而不是“调用 get_http_service”。
- 结合 AST 识别关键处理类型：分支、循环、异常捕获、await 调用、对象构造、模型 dump、字典/list 组装、文件/数据库/网络相关调用。
- 对 side effect 要保守：只有函数名、模块名、docstring、子调用或异常明确显示写文件、写数据库、网络请求、状态变更、日志记录时才写入 `side_effects`。
- 对失败节点必须描述异常发生在什么阶段、异常对该节点输出的影响，以及异常是否被上层捕获并转换为响应。
- 对叶子节点也要说明其作用；如果只能判断为“读取字段/构造对象/返回常量/资源释放”，就如实写这个较窄结论。
- 如果说明来自推断，必须在 `evidence` 中标注依据，并在报告顶部说明“方法说明和字段流均为基于运行时与源码的推断结果”。
- “它怎么处理”必须比摘要更详细，并且贴近业务。优先说明：源码每一步在处理什么变量、本次请求里这个变量的真实值是什么、本方法处理的业务对象是什么、把用户/会话/会议内容/recipe/model/session/memory 等业务数据转成什么、为什么需要这个转换、失败时对业务结果有什么影响。可以引用关键子方法作为实现位置，但不能把解释写成“按顺序调用 A、调用 B、调用 C”的流水账。
- 不要泄露敏感字段。说明文本中引用字段值前必须经过同一套脱敏和截断逻辑。

推荐 `description` 字段格式：

```json
{
  "summary": "将 HTTP 请求对象交给 ai_summary 业务服务执行，并统一包装为 API 响应。",
  "data_handling": [
    "从 Request 关联的 app container 中解析 ai_summary_service。",
    "把 ContentSummaryRequest 原样传给业务 handler。",
    "把业务返回值包装成 ApiResponse.ok；业务异常或未知异常会转换成失败响应。"
  ],
  "why": [
    "API 层需要隔离 HTTP 路由与业务服务创建逻辑。",
    "统一响应结构可以让调用方稳定读取 success/code/data/error_msg。"
  ],
  "input_fields": ["req.content", "req.user_id", "req.session_id"],
  "output_fields": ["success", "code", "data", "error_msg"],
  "child_call_purposes": [
    {
      "child": "get_http_service",
      "purpose": "从 HTTP app/container 中取得当前路由需要的业务服务实例。"
    }
  ],
  "side_effects": ["记录请求日志"],
  "evidence": ["函数名 run_http", "子调用 get_http_service/run_http_with_trace", "返回 ApiResponse"],
  "confidence": "high"
}
```

## 字段流分析

字段流是“推断结果”，不保证 100% 精确。

优先识别：

- 父方法入参字段和子方法入参字段同名
- 父方法出参字段和子方法入参字段同名
- 可序列化字段值 hash 相同
- Pydantic/dict 中可识别的字段路径一致

示例：

```json
{
  "from": "Parent.method.req.content",
  "to": "Child.method.input_text",
  "reason": "same_value_hash"
}
```

报告中必须明确说明字段流是推断结果。

## 报告样式

### JSON

保留完整调用树结构，适合二次分析。每个节点必须包含 `description` 字段；字段内容应能被其他工具稳定读取，不要只把说明塞进一段大文本。JSON 中必须同时包含：

- `timeline`：扁平调用顺序，按 `call_index` 从小到大输出。
- `tree`：完整调用树，根节点和 `children` 数组保持真实追加顺序，并带有 `call_index` 和 `parent_call_index`。
- `order_validation`：至少包含 `node_count`、`unique_call_index`、`continuous_call_index`、`tree_preorder_matches_call_index`，用于验证顺序是否可靠。
- `data_capture_summary`：统计多少方法没有生成可证明的数据处理图、多少方法捕获到了 frame locals、多少方法捕获到了 line snapshots、Python 可观察数据是否完整、为什么没捕获到、用户应该怎么调整 include/capture roots、代码结构或序列化才能拿到更完整的数据。必须明确写出 exclude 是 report_only，不会导致真实数据捕获缺失。

### HTML

颜色规则：

- 入口方法：绿色
- 普通方法：黑色
- 复杂方法：蓝色 `🔵`
- 叶子方法：红色 `🔴`

HTML 支持：

- 子调用展开/折叠
- 默认展开前 2 层，深层默认折叠
- 清晰的“调用链路图”：左侧导航必须做成类似导图/骨架的树状结构，使用连接线、缩进、节点块和展开/折叠按钮展示父子方法关系。
- 左侧导航只展示方法名称，不展示 `normal`、`leaf`、`complex`、耗时等辅助文本；这些详细信息只放在右侧方法详情里。
- 左侧导航栏底部必须放置真实可见、可拖动的左右横向滚动条，并且这个滚动条必须内嵌在左侧导航栏内部，属于左侧调用链路图自己的滚动容器，例如 `.trace-nav-scroll`。滚动条不能放在整个页面、`body`、主内容区或页面底部；拖动它时只能左右移动左侧导航树，用来查看被遮挡的深层调用链路。
- 左侧导航必须支持深层链路的横向查看：左侧导航应有固定或受控宽度，内部承载树的滚动容器使用 `overflow-x: scroll`、`overflow-y: auto`、`scrollbar-gutter: stable` 或等价方案；调用链节点文本保持单行不换行，树本体宽度应随深度自然扩展，例如使用 `white-space: nowrap`、`width: max-content` / `min-width: max-content` 或等价实现。禁止把深层依赖挤压、换行、截断成无法看清父子层级的形态。
- 左侧导航的纵向滚动和横向滚动必须彼此独立可用；导航头部可以固定，但不能遮挡左侧导航内部的底部横向滚动条。左侧导航外层不能使用会吞掉横向滚动的 `overflow: hidden`，除非横向滚动条明确放在内部真实承载树的滚动容器上。外层页面应避免出现替代左侧导航滚动的全局横向滚动条。
- 左侧导航栏必须在页面向下滚动时始终保留在视口内，不能随着右侧方法详情滚动而消失。桌面端优先使用 `position: fixed; top: 0; bottom: 0; left: 0; width: <固定宽度>` 或等价固定布局；右侧主内容通过 `margin-left` / grid 预留左栏宽度。左侧导航内部的 `.trace-nav-scroll` 承担树的纵向和横向滚动，页面纵向滚动只影响右侧详情内容。
- 右侧内容栏底部也必须放置真实可见、可拖动的左右横向滚动条，并且这个滚动条必须内嵌在右侧内容栏内部，只影响右侧方法详情内容的横向滚动。不能把右侧横向滚动条放在整个页面、`body` 或左侧导航栏底部。实现时右侧内容栏应是自己的滚动容器，例如 `.trace-main { overflow-x: scroll; overflow-y: auto; }`，内部内容使用稳定的 `min-width`，让方法详情、说明网格、原始数据等可以通过左右滑动完整查看。
- 右侧方法详情不要因为右侧可视宽度较小就把内容过度压缩或全部叠成单列；应让右侧内容本体保持一个适合阅读的最小宽度，例如 `.trace-main-content { min-width: 1100px; }`，说明区可以使用固定列数或稳定列宽。读者通过右侧内容栏内部横向滚动查看超出部分，而不是依赖页面全局横向滚动。
- 方法搜索：搜索框必须能搜索方法名、模块名和说明；搜索时禁止过滤、隐藏、重排或只显示匹配方法，必须保留完整上下游调用关系和整棵调用树。输入查询后只定位并高亮第一个按 `call_index` 最先调用到的匹配方法；同一个方法或关键字多次出现时，回车或“下一个匹配”继续按真实调用顺序跳到下一个匹配位置。
- 点击链路图中的方法必须跳转到右侧具体方法详情。
- “按调用顺序”可以作为辅助视图折叠展示，但主入口应是调用链路图。
- 展示方法说明、入参摘要、详细“它怎么处理”、出参摘要、耗时、异常和可选原始节点数据
- 右侧方法详情必须完全打平展示：按 `call_index` 顺序渲染一个连续的方法详情列表，每个方法详情是同级块。右侧禁止用嵌套 `details`、缩进树、子节点嵌套卡片或递归 DOM 表达父子关系；父子调用关系只在左侧调用链路图表达。
- 每个方法节点展开后，优先显示“它拿到了什么 / 它怎么处理 / 它交出了什么”，再按需折叠显示原始节点数据，避免读者只能看到一大段序列化对象
- HTML 不再单独展示“字段怎么流”和“为什么调用子方法”两个区块；字段流和子调用目的只能作为“它怎么处理”的补充步骤或保留在原始 JSON 中。
- HTML 顶部必须说明：方法说明和字段流均为基于运行时与源码的推断结果
- HTML 必须优先展示可搜索、可点击跳转的“调用链路图”；“按调用顺序”作为辅助视图可以折叠展示；右侧按 `call_index` 扁平展示所有方法详情
- 如果 `data_capture_summary.should_warn_user=true`，HTML 顶部必须显示红色加粗告警，明确写出“数据捕获不完整”，说明有多少方法没生成真实数据处理图、为什么没有获取到数据、用户应该如何修改才能获取完整数据。该告警不能折叠隐藏，必须在方法详情前可见。
- HTML 每个方法详情必须优先展示 `data_story` 和 `logic_story`：一句话说明、代码逻辑 + 本次运行数据、真实输入、返回前局部变量快照、数据处理图、处理步骤、真实输出/异常、内部词解释，然后再展示传统摘要、依据和原始节点数据。
- HTML 的数据处理图必须基于当前方法自己的真实输入、真实输出或真实异常。没有足够同方法数据画图时要显示“本方法没有捕获到同一方法内的真实输入到真实输出变化”，不能画模拟流程，也不能用调用关系或子调用参数替代数据处理图。
- HTML 不能因为同时存在输入和输出就自动画图；必须有可证明的字段级关系。没有字段级关系时，HTML 只展示真实输入表、真实输出表和“未捕获到可证明的字段级数据处理关系”。
- HTML 节点必须按请求调用顺序渲染，并展示或保留 `call_index`
- HTML 不展示日志方法节点

### Markdown

Markdown 使用如下格式：

```markdown
## 按调用顺序

- #1 A.method (entry, 12.3 ms, root)
- #2 B.method (normal, 4.5 ms, parent #1)
- #3 C.method (leaf, 1.2 ms, parent #1)

## 调用树

方法：#1 A.method
简介：入口方法
作用：...
数据处理：
- 先接收并关注关键输入字段。
- 从业务角度说明这些输入代表什么，例如用户、会话、会议内容、recipe 或模型策略。
- 说明本方法把这些业务数据加工成什么，或者为下游业务准备了什么上下文。
- 必要时标注对应实现位置，例如“服务解析实现见 #2 B.method”，但不要写成调用清单。
- 说明最终业务结果、失败响应或异常影响。
为什么：
- ...
副作用：
- ...
依据：...
入参：...
出参：...

  方法：#2 B.method <span style="color:red">（叶子方法 🔴）</span>
  简介：...
  作用：...
  数据处理：
  - 先接收并关注关键输入字段。
  - 说明当前方法在业务上完成的小职责。
  - 说明结果会如何影响父流程。
  为什么：
  - ...
  入参：...
  出参：...

  <span style="color:blue">逻辑说明 🔵：</span>
  - 该方法内部包含多个分支或循环，未进一步拆分为子方法。
```

Markdown 必须先输出“按调用顺序”扁平列表，再输出“调用树”。扁平列表严格按 `call_index` 排列；调用树按父子层级深度优先展示并保留每个节点的 `call_index`。不要把同模块方法聚合到一起，也不要按类型或耗时排序。Markdown 不展示日志方法节点。Markdown/HTML 都不要单独输出“字段怎么流”和“为什么调用子方法”两块内容；这些信息要合并进“数据处理/它怎么处理”。“它怎么处理”必须以业务含义为主，方法名只作为定位实现的辅助信息。

## 推荐工作流

1. 检查项目结构。
2. 如果用户没有提供 request/include/exclude/output，先询问用户。
3. 用户确认 include/capture roots 和报告展示 exclude 后，再继续。
4. 创建或使用请求追踪脚本。
5. 只执行一次目标请求。
6. 优先生成 `request_trace.json`。
7. 再由 JSON 生成 HTML 和 Markdown。
8. 检查 `timeline` 是否按 `call_index` 连续递增，`tree` 是否保留父子追加顺序。
9. 验证业务响应没有变化。
10. 检查 trace 中没有被第三方库噪声淹没。
11. 检查报告中没有日志方法节点。
12. 检查报告中没有敏感信息。
13. 检查每个节点都有结构化 `description`，并且说明基于可追溯依据。
14. 总结生成的文件和已知限制。

## 推荐命令行

HTTP 请求模式：

```bash
python scripts/request_trace.py \
  --url http://127.0.0.1:8000/api/example/run \
  --method POST \
  --json-file payload.json \
  --include src.runtime,src.business,src.platform \
  --exclude fastapi,starlette,pydantic,google,google.adk,google.genai,asyncio,typing,dataclasses,logging,loguru,structlog,src.platform.observability.logging,site-packages,tests \
  --out-dir traces/example
```

curl 文件模式：

```bash
python scripts/request_trace.py \
  --curl-file request.curl \
  --include src.runtime,src.business,src.platform \
  --exclude fastapi,starlette,pydantic,google,google.adk,google.genai,asyncio,typing,dataclasses,logging,loguru,structlog,src.platform.observability.logging,site-packages,tests \
  --out-dir traces/example
```

直接入口函数模式：

```bash
python scripts/request_trace.py \
  --entry src.runtime.api.example_api.run_http \
  --include src.runtime,src.business,src.platform \
  --exclude fastapi,starlette,pydantic,google,google.adk,google.genai,asyncio,typing,dataclasses,logging,loguru,structlog,src.platform.observability.logging,site-packages,tests \
  --out-dir traces/example
```

## 用户交互后的执行规则

拿到用户输入后，解析：

```text
request: ...
include: ...
exclude: ...
output: ...
```

如果用户输入：

```text
include: src.runtime.api,src.business
```

则使用，并由工具派生 capture roots，例如这些 include 在 `src.*` 下会派生出 `src`：

```text
include = ["src.runtime.api", "src.business"]
capture_roots = ["src"]
exclude = 默认报告展示 exclude
```

如果用户输入：

```text
include: src.runtime.api,src.business
exclude: fastapi,pydantic,google,tests
```

则使用用户指定 report-only exclude；它不影响捕获，只影响报告展示清晰度。

如果用户说：

```text
include: 默认
exclude: 默认
```

则先根据项目结构推断 include，再向用户确认一次，不要擅自执行。

## 验收清单

报告成功前必须确认：

- 用户已提供请求信息
- 用户已确认 include/capture roots
- 用户已确认报告展示 exclude，或明确接受默认报告展示 exclude；exclude 不得限制真实数据捕获
- async 方法记录的是真实返回值，不是 coroutine 对象
- trace 没有被第三方库调用淹没
- trace 没有日志方法节点，例如 `logger.info`、`logger.exception`、`setup_logging`
- JSON 包含 `timeline`，并且 `timeline[*].call_index` 连续递增
- HTML 优先展示调用链路图并保留按调用顺序辅助视图；Markdown 先展示“按调用顺序”，再展示调用树
- HTML 有清晰的调用链路图，左侧只显示方法名，支持搜索定位和下一个匹配；搜索时不能隐藏、过滤、折叠掉非匹配方法，也不能破坏上下游调用关系
- HTML 左侧调用链路图底部有内嵌在左侧导航栏内部的真实可见、可拖动左右横向滚动条，建议让左侧导航内部树容器使用 `overflow-x: scroll`；该滚动条不能出现在整个页面底部、`body` 底部或右侧主内容区底部；拖动时必须只左右移动左侧导航树。深层依赖节点不换行、不被压缩、不被截断，验收时必须能在链路深度较大时通过左侧导航内部横向滚动完整查看父子层级
- HTML 左侧导航栏在页面向下滚动查看右侧方法详情时仍固定在视口内，不能被滚没；验收时滚动到右侧详情列表底部，左侧调用链路图、搜索框和内部滚动条仍必须可见可用
- HTML 右侧内容栏底部有内嵌在右侧内容栏内部的真实可见、可拖动左右横向滚动条，建议让右侧内容容器使用 `overflow-x: scroll`、`overflow-y: auto`；该滚动条不能出现在整个页面底部或左侧导航栏底部；拖动时必须只左右移动右侧方法详情内容
- HTML 右侧方法详情内容有稳定最小宽度，说明网格、方法头、原始节点数据等不能因为右侧栏可视宽度较小而全部挤压堆叠成单列；验收时必须能通过右侧内容栏内部横向滚动查看完整内容
- HTML 右侧方法详情是按 `call_index` 打平的同级列表，不再嵌套显示上下级调用；右侧 DOM 不能用递归树、嵌套 `details` 或嵌套卡片表达父子关系
- HTML 不单独展示“字段怎么流”和“为什么调用子方法”
- HTML 中“它怎么处理”包含比摘要更详细的业务解释，不能主要由“调用某方法”构成，至少覆盖业务对象、业务处理目的、结果/异常影响中的两类信息
- HTML/Markdown 每个方法必须展示真实输入和真实输出，或明确说明本次 trace 未捕获；不能只展示方法名、调用关系和抽象解释
- HTML/Markdown 每个方法必须展示返回前局部变量快照 `real_locals`，或明确说明本次 trace 未捕获到返回前局部变量；不能只展示方法边界数据
- HTML/Markdown 每个方法必须展示 `logic_story.code_runtime_steps`，把源码步骤和本次真实运行数据结合解释；不能只展示调用链路或子方法列表
- HTML/Markdown 每个数据处理步骤都必须能追溯到当前方法自己的真实 `input`、`output` 或 `error`；禁止模拟数据、假设数据，也禁止用 `field_flow` 或子调用参数冒充当前方法的数据处理
- 数据处理步骤也可以追溯到当前方法自己的真实 `local_snapshots` / `real_locals`；这是不改业务代码获取方法内部请求数据的主要方式
- 复杂方法或有字段流的方法不能自动画图；只有捕获到同方法真实输入和真实输出/异常时才展示数据处理图。内部概念必须有直白解释
- 如果任意方法没有生成真实数据处理图，HTML/Markdown 顶部必须红色加粗提示用户：为什么没捕获到完整数据，以及用户应该如何调整 include/capture roots、方法返回值、代码拆分或定点 probe 才能得到完整数据；不能把 exclude 当作捕获缺失原因
- JSON、HTML、Markdown 节点顺序都与 `call_index` 一致，体现请求真实调用顺序
- 报告中没有敏感字段明文
- 每个方法节点都有 `description.summary`
- HTML 中每个节点展开后优先展示“作用 / 数据处理 / 为什么 / 子调用目的 / 副作用 / 依据”
- 说明无法确定时明确标注不确定性，不能把猜测写成事实
- 叶子方法是在执行结束后推断出来的
- 异常能被记录，同时原异常会被重新抛出
- `request_trace.json`、`request_trace.html`、`request_trace.md` 已生成
- 业务响应没有被改变
- 调用栈使用 `ContextVar`，具备并发隔离能力

## 失败处理

如果追踪部分失败：

- 仍然输出已经捕获到的调用链
- 输出 patch warning
- 标记失败方法、异常类型、异常信息
- 说明哪些模块命中报告展示 exclude；同时说明这些模块仍参与真实数据捕获
- 不要为了强行追踪而修改生产业务代码，除非用户明确要求
