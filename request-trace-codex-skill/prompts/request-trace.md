---
description: 交互式请求调用链追踪。先收集请求、include/capture roots、报告展示 exclude 和输出目录，再使用 request-trace 技能生成调用链报告。
---

使用 $request-trace。

调用参数：

```text
$ARGUMENTS
```

所有面向用户的输出必须使用中文。

如果调用参数中没有同时包含请求信息和 include，不要执行 trace，先向用户收集信息。

必须向用户确认以下 4 项：

1. `request`：curl 文本、curl 文件路径、URL/method/payload，或直接入口函数。
2. `include`：用户想捕获的项目模块前缀；工具可以从 `src.platform` 派生出 `src` 作为 capture roots，用来捕获同一次请求里的完整项目调用链。
3. `exclude`：报告展示时想折叠、弱化或隐藏的模块前缀；用户可回复“默认”。exclude 只影响报告展示，不影响真实 input/output 捕获。
4. `output`：输出目录；如果用户没有指定，建议 `traces/request-trace-<时间戳>`。

默认报告展示 exclude：

```text
fastapi,starlette,pydantic,google,google.adk,google.genai,asyncio,typing,dataclasses,logging,site-packages,tests
```

推荐询问：

```text
为了避免无差别 patch 影响运行，我需要先确认 4 项信息：

request: 请粘贴 curl，或提供 URL/method/payload，或提供入口函数。
include: 你想从哪些项目模块前缀开始捕获？例如 `src.platform` 会派生为项目捕获根 `src`。
exclude: 报告展示时是否使用默认折叠/弱化模块？如需调整请给出列表。exclude 不影响真实数据捕获。
output: 输出目录是否有指定？

你可以直接回复：
request: <curl 或 URL/payload/entry>
include: src.runtime.api,src.business,src.platform.recipe
exclude: 默认
output: traces/ai-summary
```

拿到用户确认后，再根据 `$request-trace` 技能流程执行：创建或使用低风险 tracing 脚本，只 patch 用户确认的 include 派生出的 capture roots；exclude 仅作为报告展示提示，不参与 wrapper 捕获判断。脚本必须在不改业务代码的前提下捕获方法边界 `input/output/error`，并通过 Python line-level trace 捕获每个项目方法在 `call/line/return/exception` 事件上的 `local_snapshots`。然后执行一次请求并生成：

- `request_trace.json`
- `request_trace.html`
- `request_trace.md`

其中 `request_trace.html` 必须遵守 `$request-trace` 技能的 HTML 样式要求：

- 左侧调用链路图底部必须有真实可见、可拖动的左右横向滚动条，并且这个滚动条必须内嵌在左侧导航栏内部，只滚动左侧调用树。不能把横向滚动条放到整个页面底部、`body` 底部或右侧主内容区底部；建议让左侧导航内部树容器使用 `overflow-x: scroll`、`overflow-y: auto`、`scrollbar-gutter: stable` 或等价方案固定保留横向滚动区域。深层依赖节点保持单行，不换行、不压缩、不截断，必须能通过左侧导航内部横向滚动完整查看父子层级。
- 左侧导航栏必须在页面向下滚动时始终保留在视口内，不能随着右侧方法详情滚动而消失。桌面端优先使用 `position: fixed` 或等价固定布局，右侧主内容预留左栏宽度；左侧导航内部滚动容器负责调用树自己的纵向和横向滚动。
- 右侧内容栏底部必须有真实可见、可拖动的左右横向滚动条，并且这个滚动条必须内嵌在右侧内容栏内部，只滚动右侧方法详情内容。不能把右侧横向滚动条放到整个页面底部、`body` 底部或左侧导航栏底部；右侧内容本体要有稳定最小宽度，避免说明网格、方法详情和原始数据因为空间小全部叠成单列，超出部分通过右侧内容栏内部横向滚动查看。
- 每个方法详情必须优先展示真实数据解释：一句话说清这个方法在干嘛、代码逻辑 + 本次运行数据、它拿到的真实输入、返回前局部变量快照、数据处理图、一步一步对真实数据做了什么、为什么这样处理、它交出的真实输出或真实异常、内部概念的小白解释。所有值必须来自本次 trace 捕获的当前方法自己的 `input`、`output`、`error` 或 `local_snapshots`；禁止模拟数据、假设数据和“例如”。数据处理图只能画当前方法内部可证明的真实数据边界，不能画调用关系、子调用参数传递或调用链路，也不能因为同时有输入和输出就自动连线。`type/repr/module/class/qualname` 这类对象元信息不能作为数据处理图核心节点。如果没捕获到同方法真实数据变化，必须直接写“未捕获到可证明的字段级数据处理关系”，不能编造。解释必须把源码步骤和本次真实数据结合起来讲，禁止写成“调用 A、调用 B、调用 C”的方法调用流水账。
- 如果报告里存在 Python 可观察数据没有捕获到的节点，HTML/Markdown 顶部必须用红色加粗提示“Python 可观察数据捕获不完整”，说明为什么没有获取到完整数据，并告诉用户应该如何调整 include/capture roots、方法返回值、局部变量可序列化性或代码拆分才能得到完整数据。默认已经启用 line-level trace；不能把 exclude 写成捕获缺失原因，因为 exclude 只控制报告展示。
- 右侧方法解释必须按 `call_index` 打平成同级列表展示，不要在右侧再嵌套上下级调用树。
- 查询只负责定位和高亮最先匹配的方法，不能过滤、隐藏、折叠或重排其他方法；多次查询/下一个匹配时按真实调用顺序继续向下定位。

如果用户说 `include: 默认`，先检查项目结构并给出建议 include，再让用户确认一次，不要擅自执行。

如果用户要求 patch 全项目，提醒风险并建议改成项目包名前缀 capture roots。
