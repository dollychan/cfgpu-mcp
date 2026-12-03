# CFGPU Client Guide

CFGPU 提供三种访问模式，共享同一套 service 层：

| 模式 | 适用场景 |
|------|---------|
| **Mode A — MCP Server** | Claude Desktop、任何 MCP Host、Inspector 调试 |
| **Mode B — Anthropic SDK Direct** | 自建 Agent，直接用 Anthropic SDK 驱动工具调用 |
| **Mode C — CLI** | 命令行脚本、Shell 管道、终端快速测试 |

所有模式都需要设置 API Token（**唯一的 secret，始终走环境变量**）：

```bash
export CFGPU_API_TOKEN=sk-...
```

### 配置：config.yaml

除 `CFGPU_API_TOKEN` 外，其余配置集中到 **config.yaml**——它是这些字段的唯一来源，每项只在一处设置。从 `config.example.yaml` 复制一份；用 `CFGPU_CONFIG` 指定路径，否则取当前目录的 `config.yaml`。缺文件时全部回退默认值（stdio 零配置可用）。优先级：**config.yaml > 内置默认**。

```yaml
transport: stdio              # stdio | streamable-http
http: {host: 0.0.0.0, port: 8080, stateless: true}   # 仅 streamable-http 用；stateless 必须为 true（多租户 token 隔离），false 会被拒绝启动
cfgpu_api: {base_url: https://www.cfgpu.com/userapi/v1, http_timeout: 120, connect_timeout: 10}  # http_timeout/connect_timeout 非正数（如 0）回退默认值
task_db:
  url: sqlite:///~/.cfgpu/tasks.db        # 或 postgresql://user:pass@host:5432/cfgpu；亦可写 $DATABASE_URL / ${VAR} 从环境变量读取（变量未设置则启动报错）
  pool_min: 1                              # Postgres 连接池（SQLite 忽略）
  pool_max: 10
disabled_models: []           # 模型黑名单；空 / 省略 = 全量加载
disabled_tools: []            # 不注册的 MCP 工具；空 / 省略 = 全量暴露
```

### 可选：接入非 CFGPU 的上游（`providers:`）

绝大多数模型由 CFGPU 平台提供，不需要这一段。个别模型跑在别的地方 —— `cfdream/minimax-h3*`（MiniMax H3 本地权重，由自建 comfy-gateway 提供），以及测试期的 `MiniMax-H3`（挂在 CFGPU 的日常环境上）。

```yaml
providers:
  comfy:
    base_url: https://<gateway-host>/v1
    auth_scheme: raw            # 裸 token，不是 `Bearer <t>`
    token_env: COMFY_GATEWAY_TOKEN
    http_timeout: 60
  cfgpu-daily:                  # CFGPU 日常环境（示例）；目前没有模型用它，可删
    base_url: https://<daily-host>/userapi/v1
    auth_scheme: bearer
    token_env: CFGPU_DAILY_API_TOKEN
    http_timeout: 120
```

CFGPU 的日常环境也要写在这里：它是**另一台主机、另一份凭据**，不是内建的 `cfgpu` provider。因此它和 comfy 一样不读调用方逐请求带来的 `Authorization`，只认自己的 `token_env` —— 多租户部署下，所有调用方共用这一份日常凭据。MiniMax-H3 曾挂在这里，现已改用内建的 `cfgpu`，逐请求令牌对它生效。

配套要在环境（或 `.env`）里放 `COMFY_GATEWAY_TOKEN=...`。

三件要知道的事：

- **没配这一段，那些模型就不存在**：不会出现在 `list_models`，不会出现在工具 schema 的 `model` 枚举，`model="auto"` 也永远选不到它们。这是有意的 —— 注册一个连不上的主机，只会让失败推迟到调用方已经选定模型之后。启动日志会写明是哪个 provider 缺失。
- **`token_env` 是该 provider 凭据的唯一来源**。它不读多租户请求头里的用户 token（那是调用方的 **CFGPU** 凭据，只属于 CFGPU），也不回退 `CFGPU_API_TOKEN`；把 `token_env` 写成 `CFGPU_API_TOKEN` 会在加载配置时直接报错。
- **`cfgpu` 自己不写在这里**，它由上面的 `cfgpu_api:` 段合成。

### 仅读环境变量的两个入口

| 变量 | 说明 |
|------|------|
| `CFGPU_API_TOKEN` | 唯一 secret。stdio / HTTP 未带 `Authorization` 头时的回退 token |
| `CFGPU_CONFIG` | config.yaml 路径（否则取 `./config.yaml`） |
| 各 provider 的 `token_env` | 仅在配了 `providers:` 时需要，例如 `COMFY_GATEWAY_TOKEN`（见上文） |

> `transport` / `http` / `cfgpu_api.*`（base_url、http_timeout、connect_timeout）/ `task_db.*` / `disabled_models` / `disabled_tools` **只在 config.yaml 配置**，不再有对应的环境变量 override，避免多处设置。需要从环境读 DB URL 时，在 `task_db.url` 写 `$DATABASE_URL` / `${VAR}`（见上文）。

### 仅环境变量（无 config.yaml 对应项）

| 变量 | 说明 |
|------|------|
| `CFGPU_LOG_LEVEL` | 日志级别（`DEBUG`/`INFO`/`WARNING`），默认 `WARNING` |
| `CFGPU_DRY_RUN` | 非空时每次 POST 前在 INFO 日志打印 URL 和 payload，然后照常发送 |
| `CFGPU_LOG_RESPONSES` | 非空时每次 HTTP 响应体以缩进 JSON 在 INFO 日志打印，便于核对 adapter / card.md |
| `CFGPU_DOTENV` | 自定义 `.env` 路径，默认 `./.env` |

> **`.env` 自动加载**：启动时若当前目录存在 `.env`（或 `CFGPU_DOTENV` 指定的文件），其中的变量会被自动注入环境——免去每次手动 `export`。已存在的真实环境变量优先，不会被 `.env` 覆盖（`env > .env > config.yaml`）。`.env` 常含密钥（`CFGPU_API_TOKEN`、`$DATABASE_URL` 指向的 DB URL），已在 `.gitignore` 中，切勿提交。

---

## Mode A — MCP Server（stdio）

### 配置 Claude Desktop

在 `~/Library/Application Support/Claude/claude_desktop_config.json` 中添加：

```json
{
  "mcpServers": {
    "cfgpu": {
      "command": "cfgpu-mcp",
      "env": {
        "CFGPU_API_TOKEN": "sk-..."
      }
    }
  }
}
```

或者用绝对路径（适合 venv 环境）：

```json
{
  "mcpServers": {
    "cfgpu": {
      "command": "/path/to/venv/bin/cfgpu-mcp",
      "env": {
        "CFGPU_API_TOKEN": "sk-..."
      }
    }
  }
}
```

配置后重启 Claude Desktop，即可在对话中使用 `generate_image`、`generate_video`、`generate_audio`、`understand_vision` 等工具。

> **MCP 工具命名**：MCP server 内部名称为 `cfgpu`。Claude Desktop 等 MCP Host 直接以原始名称展示工具（`generate_image` 等）。如果使用 `langchain-mcp-adapters` 之类的第三方 MCP 客户端加载工具，客户端通常会自动拼接 server 名作为前缀，工具名变为 `cfgpu_generate_image`、`cfgpu_generate_video` 等。若需与 Mode B 的 `get_langgraph_tools()` 保持命名一致，建议直接使用 Mode B3，跳过 MCP 协议层。

### 可选：屏蔽部分模型

在 config.yaml 的 `disabled_models` 黑名单里列出**不要加载**的模型 —— 写 `model_name`（工具参数用的那个）即可，`adapter_id` / `cfgpu_model_id` 也认；省略 / 留空 = 全量加载：

```yaml
disabled_models:
  - wan-video-fast
  - doubao-seedream-5-0-lite
```

被禁用的模型不会注册：不出现在 `list_models`，不出现在工具 schema 的 `model` 枚举，`model="auto"` 也永远选不到它。

这里是黑名单而不是白名单：模型只会越来越多，「列出要排除的」在新增模型后依然正确，而白名单会把每个新模型都默默挡住，直到有人想起来去补一笔。

禁用一个被别的模型 `extends:` 的父模型是安全的 —— 变体是从 YAML 继承字段，不是从注册后的 adapter。

> 旧的 `enabled_models` 白名单已被移除。config.yaml 里如果还留着**非空**的 `enabled_models`，启动会直接报错（两者含义相反，静默忽略会把本该关掉的模型全部放出来）；留着空值只是一条警告。

### 可选：裁剪暴露的 MCP 工具

在 config.yaml 的 `disabled_tools` 里列出**不要注册**的工具，例如只做图的部署不必把视频/音频工具塞进每一次模型上下文：

```yaml
disabled_tools:
  - generate_audio
  - understand_vision
```

可用的名字：`generate_image`、`generate_video`、`generate_audio`、`understand_vision`、`task_status`、`task_wait`、`list_models`、`list_model_profiles`、`list_voice_profiles`、`get_model_card`、`search_templates`、`get_template`。写错名字会在启动时报错 —— 这个字段的意义就是「某个工具不暴露」，拼错却静默通过，恰好等于没生效。

被禁用的工具是**注销**而非隐藏：客户端硬调它会得到 "unknown tool"。注意 `task_status` / `task_wait` 是异步任务取结果的唯一入口，和 `generate_video` 一起留着才有意义。

该配置只作用于 MCP（Mode A）。Mode B / Mode C 直接调 service 层，用 `get_anthropic_tools(tools=[...])` 自行筛选。

### 模板库：`search_templates` / `get_template`

官方模板库是全租户共享的只读知识库，检索不带用户身份。三类记录：`case`（完整案例 prompt）、`template`（带 `[占位符]` 的骨架）、`style`（视觉方向：适用场景、要点、避坑）。

- `search_templates(query?, kind?, media?, genres?, scenes?, styles?, model?, limit=10, cursor=0)` 返回卡片：`id / version / kind / title / summary / 分类 / tags / verified_on / cover / source`，外加 `total`、`next_cursor`、`matched_terms` / `missing_terms`、`catalog_version`。不带 `query` 是浏览模式，按人工排序。分类过滤同一维度内任一命中、跨维度同时满足；写了词表外的取值会报错并列出合法取值。传 `model` 时，实测过该模型的记录排在前面，其余记录照常返回。
- `get_template(template_id, version?)` 返回整条记录；不传 `version` 取最新版本。要复现旧作品就传当时记下的版本号——已发布版本的内容永远不变；被下架的记录只返回下架原因。
- 返回 `available: false` 表示模板库没加载成功，**不等于**没有匹配结果。
- 正文是与模型无关的写法，不含任何模型专用的标签或分镜语法；按目标模型改写由服务端在生成时完成。
- `cover` 是示例图：`{url, usage: "reference-only", origin, author, source_url}`，没有封面或部署没配公共地址时为 `null`。封面都是第三方示例图，**只作参考**：展示时注明来源和「版权归原作者」，不要把它当生成素材传给 `generate_*`。图片由独立的公共只读服务 cfdream-file-server 的 `/covers/` 提供（与 MCP 进程分开、无鉴权、只读）；`url` 用的是 `config.example.yaml` 里 `public_http.public_base_url` 配置的基址。

### 使用 MCP Inspector 调试

```bash
# 需要 Node.js 环境
npx -y @modelcontextprotocol/inspector --env CFGPU_API_TOKEN=sk-... cfgpu-mcp
```

浏览器打开 `http://localhost:5173`，依次执行：
1. `initialize` — 确认握手成功
2. `tools/list` — 查看所有可用工具
3. 选择工具并填写参数，直接调用

### streamable-http（多租户、可水平扩展）

把 config.yaml 的 `transport` 设为 `streamable-http`，server 改用 HTTP 传输，可放在 LB 后跑多个实例：

```yaml
transport: streamable-http
http: {host: 0.0.0.0, port: 8080, stateless: true}
task_db:
  url: postgresql://user:pass@host:5432/cfgpu   # 多实例必须用共享 DB（Postgres）
```

```bash
pip install -e ".[http]"            # HTTP 传输需要（uvicorn）
pip install -e ".[postgres]"        # Postgres 后端需要（多实例）
CFGPU_CONFIG=./config.yaml cfgpu-mcp # 监听 http://0.0.0.0:8080/mcp
```

**逐请求 token**：HTTP 模式下，每个 MCP 请求用自己的 `Authorization: Bearer <token>` 头携带各自的 CFGPU Token——不再全局共用 `CFGPU_API_TOKEN`。未带头时回退到 `CFGPU_API_TOKEN` 环境变量。

**断点续查**：`wait=false` 提交后立即返回句柄；客户端周期性调 `task_status(...)`（每次都带 token），服务端借此实时推进任务。即使客户端断开，凭这个句柄重连仍可查到结果。传了 `request_id` 的调用，句柄就是它自己传的那个值（响应里不再另给 `task_id`）；没传的调用拿回服务端生成的 `task_id`，把它传给 `task_status` 的 `request_id` 参数即可。

**同步模型也能续查了 —— 前提是提交时带了 `request_id`。** 任务行现在在上游 POST **之前**就落库，主键就是调用方给的 `request_id`，所以一次 `generate_image` 哪怕整个响应都丢了（超时 / 断连 / 服务重启），拿同一个 `request_id` 调 `task_status` 就能查到它的最终状态和产物。没带 `request_id` 的调用回落到服务端自生成的 id，那个 id 只在响应里出现一次——响应丢了就没了。**要恢复能力，就把 `request_id` 当必填字段来用。**

> 多实例水平扩展必须用 Postgres：本地 SQLite 文件无法跨实例共享。单实例 HTTP 用 SQLite 亦可。详见 `docs/streamable/http-mcp-servers.md`。

---

## Mode B — Anthropic SDK Direct（Agent 模式）

不启动 MCP Server，而是将工具 schema 注入 Anthropic API，收到 `tool_use` 后调用 `dispatch_tool()` 路由到 service 层。

### 安装

```bash
pip install cfgpu-mcp anthropic
```

### 完整示例

```python
import asyncio
import anthropic
from cfgpu_mcp.tool_registry import get_anthropic_tools
from cfgpu_mcp.agent.dispatcher import dispatch_tool
from cfgpu_mcp.config import close

client = anthropic.Anthropic()

async def run_agent(user_message: str):
    # 获取所有工具的 schema（Anthropic API 格式）
    tools = get_anthropic_tools()

    messages = [{"role": "user", "content": user_message}]

    while True:
        response = client.messages.create(
            model="claude-opus-4-7",
            max_tokens=4096,
            tools=tools,
            messages=messages,
        )

        # 追加 assistant 回复
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason != "tool_use":
            # 无工具调用，对话结束
            for block in response.content:
                if hasattr(block, "text"):
                    print(block.text)
            break

        # 处理所有工具调用
        tool_results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            print(f"[tool] {block.name}({block.input})")
            result = await dispatch_tool(block.name, block.input)
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": str(result),
            })

        messages.append({"role": "user", "content": tool_results})

    await close()  # 清理 HTTP 客户端和 DB 连接

asyncio.run(run_agent("帮我生成一张熊猫在雪地里的图片"))
```

### 只加载部分工具

```python
# 只加载视频相关工具
tools = get_anthropic_tools(task_types=["video"])

# 只加载指定工具
tools = get_anthropic_tools(tools=["generate_image", "list_models"])
```

### 只加载部分模型

在 config.yaml 的 `disabled_models` 黑名单里排除，或在代码中提前初始化 registry：

```python
from cfgpu_mcp.config import get_registry

# 只加载两个模型（影响 auto 路由和 list_models 结果）
get_registry(enabled_models=["wan-2-0-fast", "doubao-seedream-5-0-lite"])

# 或反过来，排除若干模型
get_registry(disabled_models=["wan-2-0-fast"])
```

`enabled_models` 白名单只保留在代码入口（嵌入方常常明确知道自己要哪几个），config.yaml 那侧只有黑名单。两者可以同时给，同一个模型被两边点到时**黑名单赢**。

### 直接调用 service 层（不经过 Agent）

如果不需要 LLM 决策，可直接调用 service 函数：

```python
import asyncio
from cfgpu_mcp.service import image as image_svc, video as video_svc
from cfgpu_mcp.config import close

async def main():
    # 生成图片，等待完成
    result = await image_svc.generate_image(
        prompt="a red panda in the snow",
        model="auto",           # 单个 id "doubao-seedream-5-0-lite"，或候选列表 ["doubao-seedream-5-0-lite", "seedream"] 在范围内选优
        aspect_ratio="16:9",
        resolution="2K",
        quality_tier="balanced",
        wait=True,
        return_metadata=True,
    )
    print(result["urls"])       # ['https://...']
    print(result["model_used"]) # 'seedream-v3'

    # 生成视频，不等待（异步任务）
    task = await video_svc.generate_video(
        prompt="waves crashing on a beach",
        model="wan-2-0-fast",
        duration_seconds=5,
        aspect_ratio="16:9",
        resolution="720p",
        with_audio=True,
        watermark=False,        # 默认 false；不支持水印字段的模型会忽略
        wait=False,             # 立即返回 task_id
    )
    print(task["task_id"])      # 'task-abc123'

    await close()

asyncio.run(main())
```

### 在 prompt 里按名字引用图片（`image_refs`）

`generate_image` / `understand_vision` 接受 `image_refs`：与图片列表（`reference_images` /
`images`）等长、同序，每张图一个调用方自己的句柄。prompt 里写 `[[<句柄>]]`，服务端在发送前
替换成模型认识的序号（`图1`、`图2`……），对所有模型都成立，不依赖是否传了 `regions`：

```python
await image_svc.generate_image(
    prompt="以 [[own]] 的服饰为准，舞姿参照 [[pose]]",   # 上游收到：以 图1 的服饰为准，舞姿参照 图2
    reference_images=["https://.../a.png", "https://.../b.png"],
    image_refs=["own", "pose"],
)
```

对不上任何句柄或标记名的 `[[...]]`：`validate_only=True` 预检时以 `invalid_params` 拒绝（错误信息
列出可用占位符）；正式调用（`validate_only=False`）不拒绝，而是去掉括号当普通文字发出——见下方
「预检严格、正式调用兼容」。宿主若有自己的素材 id（如 `m_31b5b08b`），
直接把它当句柄传进 `image_refs` 即可，不必自己换算序号——素材列表一重排，写死的序号就会悄悄指错图。

`generate_video` 同样接受句柄：`image_refs` / `video_refs` / `audio_refs` 分别与 `reference_images` /
`reference_videos` / `reference_audios` 同序等长（不打算点名的素材填空串 `""`）。服务端按所选模型的写法
渲染 `[[句柄]]`——各模型写法与编号规则不同（有的按类型各自编号，有的视频、图片连续编号），换模型不用改 prompt：

```python
await video_svc.generate_video(
    prompt="[[hero]] 抱着 [[guitar]] 弹琴，[[friend]] 在旁边看着",
    reference_videos=["https://.../friend.mp4", "https://.../hero.mp4"],
    video_refs=["friend", "hero"],
    reference_images=["https://.../guitar.png"],
    image_refs=["guitar"],
)
```

两条只在视频上有的规则：有些模型**只使用 prompt 里点名的参考素材**，没点名的会被静默忽略、照常计费，
这类模型在预检时拒绝「有参考素材没被点名」的请求（`model="auto"` 时改选别的模型）；有些素材类型在某些
模型上只有固定用途（例如作为主体的音色），不能在 prompt 里点名，预检时写了 `[[句柄]]` 也会被拒绝。prompt 里手写
序号（「图片1」「视频2」之类）不会被拒绝，但结果里会多一条 `prompt_note` 提醒改用 `[[句柄]]`。

媒体槽的 `x-cfgpu-media` 注解带 `refs` 字段，指明该槽对应的句柄列表名（`reference_videos` → `video_refs`），
宿主可以据此用自己的素材 id 自动填写，无需按名字猜。

视频 prompt 的结构也用同一套写法，服务端按所选模型渲染成它认的镜头、台词格式：

| 写法 | 含义 |
|---|---|
| `[[shot 0-3]]` | 一个镜头开始，0–3 秒（可写小数；镜头按时间顺序、不重叠、不超过视频时长） |
| `[[say S1: 原话]]` | 说出来的台词，逐字保留；说话人可省（`[[say: 原话]]`），语言可指定（`[[say S1 lang=en: …]]`） |
| `[[text: 文字]]` | 画面里要出现的文字，逐字、不翻译 |
| `[[sound: …]]` / `[[music: …]]` | 环境声 / 背景音乐 |

```python
await video_svc.generate_video(
    prompt="[[shot 0-3]] [[hero]] 在雨夜街头行走 [[sound: 雨声]] "
           "[[shot 3-6]] 她抬头看向招牌 [[text: 营业中]]，说 [[say S1: 就是这里。]]",
    reference_images=["https://.../hero.png"],
    image_refs=["hero"],
    duration_seconds=6,
)
```

预检时，写错语法（`[[shot 6-3]]`、`[[say]]` 缺冒号）或镜头重叠会直接以 `invalid_params` 拒绝；镜头超出所选
模型的时长、模型不支持某个标记、渲染后超过模型的 prompt 长度上限，则是该模型不可用（`model="auto"` 时改选别的模型）。
句柄不能叫 `shot` / `say` / `text` / `sound` / `music`。

`prompt_extend`（服务端扩写 prompt）不传时默认开启，但 prompt 用了 `[[...]]` 写法时默认关闭，因为扩写会改动
写好的镜头、台词和素材指代；显式传 `true` / `false` 则按传入的来。不需要自己写任何模型的镜头编号或时间码格式。`[[shot]]` 表示切到新镜头；一镜到底里的逐秒节拍直接用文字写（「0–1秒：…」）。

`generate_image` 同样认 `[[text: 文字]]`（画面里要逐字出现的文字），其余结构标记只用于视频，写在图片 prompt 里预检时会被拒绝。

#### 预检严格、正式调用兼容

上面所有关于 `[[...]]` 和句柄表的拒绝，都只在 `validate_only=True` 时发生。正式调用（`validate_only=False`）
不因它们拒绝，而是按一条规则修复：**用不上的 `[[...]]` 去掉括号、原文当普通文字发出，从不猜它指的是哪个素材**
（猜错的结果会计费、看着还合理）。用得上的照常按模型渲染。理由：预检是发现错误的地方；到正式调用时，要么是
已经通过预检的方案，要么是人在审批卡片上改过的版本，此时拒绝只会把请求扔掉。

| 情况 | 预检（`true`） | 正式调用（`false`） |
|---|---|---|
| `[[xxx]]` 对不上任何句柄 / 标记名 | 拒绝 | 写成 `xxx` |
| 句柄表比素材列表长 / 短 | 拒绝 | 整张句柄表作废（不截断、不补齐——对不齐时无法知道哪个句柄对应哪个素材），其中的 `[[…]]` 都当文字 |
| 同一句柄出现两次、含 `#[]`、是保留关键字 | 拒绝 | 该句柄作废，`[[它]]` 当文字 |
| `[[标记1]]` 在多张图上都有、`[[句柄#标记]]` 对不上 | 拒绝 | 当文字；对应的区域照常追加在 prompt 末尾，不丢 |
| 结构标记写错、镜头重叠、镜头超出时长 | 拒绝 | 当文字 |
| 模型不能点名某类素材、不支持某个标记 | 该模型不可用 | 当文字（仅限指定了具体模型） |
| 「有参考素材没被点名」 | 该模型不可用 | 放行（仅限指定了具体模型） |
| 渲染后超过 prompt 长度上限 | 该模型不可用 | 仍不可用（与占位符无关，上游也会拒） |

最后三行是按模型的检查，只在请求指定了**一个具体模型**时放宽。`model="auto"` 或候选列表时它们照旧用于选模型：
绕开一个会悄悄忽略参考素材的模型没有代价。预检会把选中的模型写进 `corrected_args`，照着合并后正式调用的就是具体模型。
模板库（`get_template`）返回的正文里也可能带这些标记：填好里面的 `[槽位]`、保留标记本身即可。

### 轮询异步任务

```python
from cfgpu_mcp.service import task as task_svc

async def poll():
    # 查询状态：未完成时返回 {<句柄>, status, elapsed_seconds} 信封；一旦成功，返回与
    # generate_* 完全一致的扁平结果（顶层 urls/expires_at/...）；失败则抛 CFGPUError(task_failed)。
    status = await task_svc.get_status("task-abc123")
    if "urls" in status:
        print(status["urls"])             # 已成功
    else:
        print(status["status"],            # 'pending' | 'running'
              status["elapsed_seconds"])   # 已等待秒数——报它，不要自己估

    # 等待完成（内置指数退避轮询）→ 成功时直接是扁平结果，结构同 generate_*
    result = await task_svc.wait_for_task("task-abc123", timeout=300)
    print(result["urls"])
```

---

## Mode B2 — OpenAI SDK Direct

使用 `get_openai_tools()` 生成 OpenAI 格式 schema，`openai_dispatch_tool()` 处理响应中的工具调用。

### 安装

```bash
pip install cfgpu-mcp openai
```

### 完整示例

```python
import asyncio
import json
from openai import AsyncOpenAI
from cfgpu_mcp.agent.openai_tools import get_openai_tools, openai_dispatch_tool
from cfgpu_mcp.config import close

client = AsyncOpenAI()

async def run_agent(user_message: str):
    tools = get_openai_tools()
    messages = [{"role": "user", "content": user_message}]

    while True:
        response = await client.chat.completions.create(
            model="gpt-4o",
            tools=tools,
            messages=messages,
        )
        msg = response.choices[0].message
        messages.append(msg)

        if msg.tool_calls is None:
            print(msg.content)
            break

        for tc in msg.tool_calls:
            print(f"[tool] {tc.function.name}({tc.function.arguments})")
            # arguments 是 JSON 字符串，openai_dispatch_tool 会自动解析
            result = await openai_dispatch_tool(tc.function.name, tc.function.arguments)
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

    await close()

asyncio.run(run_agent("帮我生成一张熊猫在雪地里的图片"))
```

### 过滤工具

```python
# 只加载图片相关工具
tools = get_openai_tools(task_types=["image"])

# 指定工具白名单
tools = get_openai_tools(tools=["generate_image", "list_models"])
```

---

## Mode B3 — LangGraph

使用 `get_langgraph_tools()` 返回 `StructuredTool` 列表，`args_schema` 直接复用 `tool_registry.py` 中的 Pydantic 模型，schema 定义保持单一来源。工具名为原始名称（`generate_image` 等），**不含** MCP server 前缀，与 Mode B / Mode B2 保持一致。

### 安装

```bash
pip install cfgpu-mcp langchain-core langgraph langchain-anthropic
# 或使用 OpenAI 作为驱动模型：
pip install cfgpu-mcp langchain-core langgraph langchain-openai
```

### prebuilt ReAct Agent（最简）

```python
import asyncio
from langchain_anthropic import ChatAnthropic
from langgraph.prebuilt import create_react_agent
from cfgpu_mcp.agent.langgraph_tools import get_langgraph_tools
from cfgpu_mcp.config import close

tools = get_langgraph_tools()
model = ChatAnthropic(model="claude-opus-4-7")
agent = create_react_agent(model, tools)

async def main():
    result = await agent.ainvoke({
        "messages": [("user", "帮我生成一张熊猫在雪地里的 16:9 图片")]
    })
    print(result["messages"][-1].content)
    await close()

asyncio.run(main())
```

### 过滤工具

```python
# 只加载视频工具
tools = get_langgraph_tools(task_types=["video"])

# 指定工具白名单
tools = get_langgraph_tools(tools=["generate_image", "list_models"])
```

### 自定义 Graph（需要多步控制）

```python
from langgraph.graph import StateGraph, MessagesState, END
from langgraph.prebuilt import ToolNode

tool_node = ToolNode(tools)

def should_continue(state: MessagesState) -> str:
    return "tools" if state["messages"][-1].tool_calls else END

builder = StateGraph(MessagesState)
builder.add_node("agent", lambda s: {
    "messages": [model.bind_tools(tools).invoke(s["messages"])]
})
builder.add_node("tools", tool_node)
builder.set_entry_point("agent")
builder.add_conditional_edges("agent", should_continue)
builder.add_edge("tools", "agent")

graph = builder.compile()
```

> **注意**：LangGraph 的 `ToolNode` 自动以 `await` 调用 async 函数，无需手动处理。资源清理仍需在程序退出时调用 `await close()`。

---

## Mode C — CLI

### 安装

```bash
pip install "cfgpu-mcp[cli]"
```

### 生成图片

```bash
# 基础用法（自动选模型，等待完成，URL 输出到 stdout）
cfgpu generate image "a red panda in the snow"

# 指定模型和参数（同步模型 — Seedream 系列）
cfgpu generate image "富士山日出" \
  --model doubao-seedream-5-0-lite \
  --aspect-ratio 16:9 \
  --resolution 2K \
  --quality-tier best

# 异步模型 — GPT Image 2 / Nano Banana（轮询返回结果）
cfgpu generate image "cyberpunk cityscape" \
  --model gpt-image-2 \
  --aspect-ratio 16:9

cfgpu generate image "watercolor landscape" \
  --model nano-banana-2 \
  --resolution 2K

# 使用参考图
cfgpu generate image "same style portrait" \
  --reference-images https://example.com/ref1.jpg \
  --reference-images https://example.com/ref2.jpg

# 组图（一次生成多张关联图片，1-15 张；doubao-seedream-* 与 wan2.7-image 支持）
cfgpu generate image "四格漫画分镜" --model doubao-seedream-5-0-lite -n 4

# 万相 2.7 图像（同步）— 文生图 / 多图编辑 / 图像集，1K/2K 两档
cfgpu generate image "一间有着精致窗户的花店，漂亮的木质门，摆放着花朵" \
  --model wan2.7-image --aspect-ratio 16:9 --resolution 2K

# 万相 2.7 多图编辑：图片在参数里的顺序就是 prompt 里的「图1」「图2」
cfgpu generate image "把图2的涂鸦喷到图1的车上" \
  --model wan2.7-image \
  --reference-images https://example.com/car.webp \
  --reference-images https://example.com/paint.webp

# 输出完整 JSON（含元数据）
cfgpu generate image "..." --metadata --json
```

### 生成视频

```bash
# 基础用法
cfgpu generate video "waves crashing on a beach" --model wan-2-0-fast

# 指定时长和分辨率（1080p：WAN 2.0 / Seedance 1.5 Pro / HappyHorse 支持；WAN 2.0 Fast 文生视频不支持 1080p；-d -1 = 智能时长，仅 WAN 2.0 / Seedance）
cfgpu generate video "..." -d 8 -r 1080p --no-audio

# 图生视频（指定首帧）
cfgpu generate video "zoom out slowly" \
  --first-frame https://example.com/frame.jpg

# 首帧 + 尾帧
cfgpu generate video "transition between scenes" \
  --first-frame https://example.com/start.jpg \
  --last-frame  https://example.com/end.jpg

# 多模态参考（视频 + 音频）
cfgpu generate video "..." \
  --reference-videos https://example.com/ref.mp4 \
  --reference-audios https://example.com/bgm.mp3

# HappyHorse — 多参考图生视频（reference_to_video）
cfgpu generate video "身着旗袍的女性，低角度仰拍" \
  --model happyhorse-1-0-r2v \
  --reference-images https://example.com/ref1.jpg \
  --reference-images https://example.com/ref2.jpg

# Kling Video O1（可灵 O1）/ Kling V3 Omni（可灵 V3 全能版）— resolution+aspect_ratio 自动映射为像素 size
cfgpu generate video "一只可爱的橘猫在阳光下奔跑，慢镜头，电影质感" \
  --model kling-video-o1 -r 1080p -d 5
cfgpu generate video "..." --model kling-v3-omni -r 1080p -d 5

# Kling — 首帧 / 首尾帧 / 参考图（都进 image_list），参考视频进 video_list（refer_type=feature）
cfgpu generate video "首帧变尾帧" --model kling-video-o1 -r 720p \
  --first-frame https://example.com/start.png \
  --last-frame https://example.com/end.png
cfgpu generate video "跟随参考视频运镜" --model kling-v3-omni -r 1080p \
  --reference-videos https://example.com/ref.mp4
# 视频编辑（把源视频当 base）：统一 Schema 无「编辑 vs 参考」之分，源视频照常放 reference_videos，
#   再加 model_specific {"refer_type": "base"}（可加 "keep_original_sound": "yes" 保留原声）
#   此时 seconds 不下发，时长跟随源视频；只能一段视频
# 有参考视频时（feature 或 base），图片只能走 --reference-images，不能当首帧 / 尾帧
# 带参考视频时 sound 只能为 off：一律下发 off，validate_only 钉成 with_audio=false
# 不支持 --reference-audios（请求体没有音频输入槽位）；--last-frame 必须与 --first-frame 同时给出

# 万相 2.7（wan-2-7-t2v）— 文生视频，支持电影级分镜叙事；需显式时长（不支持 -1 智能时长）；
# 可选一条驱动音频（reference_audios → input.audio_url），口型与动作对齐音轨
cfgpu generate video "侦探追查故事：第1个镜头[0-3秒]雨夜街头...第2个镜头[3-6秒]..." \
  --model wan-2-7-t2v -r 720p -d 5

# 万相 2.7（wan-2-7-i2v）— 图生视频（首帧，可选尾帧/驱动音频）或视频续生（一个源视频，可选尾帧）；需显式 2–15 秒时长
cfgpu generate video "一只猫在草地上奔跑" \
  --model wan-2-7-i2v --first-frame https://example.com/cat.jpg -r 720p -d 5
# 音频驱动口型：reference_audios 映射为 driving_audio
cfgpu generate video "少年跟随说唱音频演唱" \
  --model wan-2-7-i2v --first-frame https://example.com/rap.png \
  --reference-audios https://example.com/rap.mp3 --last-frame https://example.com/end.png -d 5
# 视频续生：唯一的 reference_videos 项映射为 first_clip
cfgpu generate video "女孩继续向前走出画面" \
  --model wan-2-7-i2v --reference-videos https://example.com/source.mp4 -d 10

# 万相 2.7（wan-2-7-r2v）— 参考生视频，需 ≥1 个参考视频/图片；提示词可引用「视频1」「图片3」
cfgpu generate video "视频2抱着图片3在咖啡厅弹民谣，视频1笑着看着视频2" \
  --model wan-2-7-r2v \
  --reference-videos https://example.com/role1.mp4 \
  --reference-videos https://example.com/role2.mp4 \
  --reference-images https://example.com/object4.png -r 720p -d 5

# 万相 2.7（wan-2-7-videoedit）— 视频编辑，需 1 个源视频（reference_videos）+ 可选参考图
cfgpu generate video "将视频中女孩的衣服替换为图片中的衣服" \
  --model wan-2-7-videoedit \
  --reference-videos https://example.com/src.mp4 \
  --reference-images https://example.com/clothes.png -r 720p -d 5

# 万相 2.6 — 与 2.7 的 input 形态不同（扁平字段，非 media 数组），但 CLI 用法一致
cfgpu generate video "侦探追查故事，电影级分镜..." --model wan-2-6-t2v -r 720p -d 5
# 2.6 图生视频：首帧 → img_url，可选音频（reference_audios[0]）→ audio_url（如音频驱动 rap）；支持 2–15 秒，默认 1080P
# 多镜头：prompt 里写两个以上 [[shot a-b]] 时自动发 shot_type=multi（2.6 仅在 prompt_extend 开启时出多镜头，不传即开启）
cfgpu generate video "少年说唱 rap" --model wan-2-6-i2v \
  --first-frame https://example.com/rap.png \
  --reference-audios https://example.com/rap.mp3 -r 720p -d 5
# 2.6 参考生视频：reference_videos/images 合并为扁平 reference_urls
cfgpu generate video "character1在沙发上开心地看电影" --model wan-2-6-r2v \
  --reference-videos https://example.com/vace.mp4 -r 720p -d 5

# Grok Imagine Video（cf-imagine-video / cf-imagine-video-1.5）— 文生/图生短视频，恒定同步输出音频
# 两者 API 形状相同，只差价格档位：cf-imagine-video 更便宜（0.275 / 0.385 元每秒，480P 以上统一价），
# cf-imagine-video-1.5 分三档（0.44 / 0.77 / 1.32 元每秒）
cfgpu generate video "镜头不动，石灯上的蚂蚁正在爬行，背景花草随风轻微晃动" \
  --model cf-imagine-video -r 720p -d 10
cfgpu generate video "..." --model cf-imagine-video-1.5 -r 720p -d 10
# 图生视频：--first-frame 与 --reference-images 都进同一个 refer_images 数组（首帧排第一）
cfgpu generate video "石灯上的蚂蚁正在爬行" --model cf-imagine-video-1.5 \
  --first-frame https://example.com/stone.jpeg -r 720p -d 10
# 不支持 --last-frame / --reference-videos / --reference-audios；需显式时长（不支持 -1）
# --no-audio 不生效（请求体没有声音开关，音频恒定生成）

# 去除水印（watermark 已是一等公民参数，无需走 model_specific）
cfgpu generate video "..." --no-watermark
cfgpu generate image "..." --no-watermark      # gpt-image-2 / nano-banana 不支持，忽略

# 传入其它模型特有参数
cfgpu generate video "..." --model-specific '{"tools": [{"type": "web_search"}]}'
```

> `watermark` 是通用参数（`--watermark/--no-watermark`，service 层 `watermark=True/False`），
> 默认为 `false`。对支持的模型，未显式传入时仍会将 `false` 写入上游 payload；
> `MiniMax-H3` 上它写作 `aigc_watermark`（AIGC 标识水印），同样会显式写入。
> GPT Image / Nano Banana、Grok、Kling 和 `cfdream/minimax-h3*` 等没有 watermark 请求字段的模型会忽略它。

### 生成音频（语音合成 / text-to-speech）

```bash
# 豆包语音合成 2.0（seed-tts-2-0）— 异步模型，speaker 选音色
cfgpu generate audio "明朝开国皇帝朱元璋也称这本书为，万物之根" \
  --model seed-tts-2-0 --voice zh_female_xiaohe_uranus_bigtts

# MiniMax 语音 2.8 HD / Turbo — 同步模型，voice_id 选音色，支持 speed/volume/pitch/emotion
cfgpu generate audio "今天是不是很开心呀(laughs)，当然了！" \
  --model minimax-speech-2-8-hd --voice male-qn-qingse --emotion happy
cfgpu generate audio "更快更省的合成" --model minimax-speech-2-8-turbo --speed 1.2

# 调整输出格式与采样率（wav/flac 仅 MiniMax；pcm/ogg_opus 两族都支持；不指定时一律 mp3）
cfgpu generate audio "..." --format wav --sample-rate 24000

# seed-tts 的语速/音量/音调/码率：--speed/--volume 取 0.5–2.0，--pitch 取 -12–12，--bitrate 取 64000/160000
cfgpu generate audio "慢一点读" --model seed-tts-2-0 --speed 0.8 --pitch -2

# seed-tts 的其余上游字段（ssml、explicit_language、发音词典……）走 --model-specific，按 payload 形状逐层合并；
# additions 写成对象即可（适配器负责序列化成上游要求的 JSON 字符串）
cfgpu generate audio "我在北京用 mobile 说 omg" --model seed-tts-2-0 \
  --model-specific '{"req_params": {"additions": {"pronunciation_dict": {"tone": ["北京/(bei3)(jing1)", "omg/oh my god"]}}}}'

# pronunciation_dict / language_boost / voice_modify 等 MiniMax 专有字段走 --model-specific，
# 按 payload 形状逐层合并（input → voice_setting / audio_setting / voice_modify），不会覆盖 text
cfgpu generate audio "处理危险" --model minimax-speech-2-8-hd \
  --model-specific '{"input": {"pronunciation_dict": {"tone": ["处理/(chu3)(li3)"]}, "voice_modify": {"sound_effects": "spacious_echo"}}}'
```

> `seed-tts-2-0` 为异步（提交后轮询 `/voice/tasks/{task_id}`，产物是音频 URL），MiniMax 两款为同步（POST 直接返回结果）。
> **MiniMax 不返回 URL**：音频以十六进制字符串内联在 `output.data.audio`，服务端解码后放进 `inline_media`（见 §返回值格式），`urls` 为空数组。
> `--emotion` 仅 MiniMax 支持，seed-tts 收到会在本地拒绝（`model="auto"` 时改路由到 MiniMax）；MiniMax speech-2.8 的取值是 `happy/sad/angry/fearful/disgusted/surprised/calm/fluent`，**不支持 `whisper`**。`--speed/--volume/--pitch/--bitrate` 两族都支持，取值范围各不相同，越界在本地拒绝，不会被悄悄夹到边界。
> MiniMax speech-2.8：`speed` 0.5–2，`volume` (0, 10]，`pitch` -12–12；`audio_format` 支持 `mp3/wav/flac/pcm/ogg_opus`（`ogg_opus` 发给上游时写作 `opus`）；`sample_rate` 取 8000/16000/22050/24000/32000/44100，`ogg_opus` 只能取 8000/16000/24000（缺省 24000；文档列出的 12000/48000 过不了中转的参数校验）；`bitrate` 取 32000/64000/128000/256000 且**只对 mp3 有效** —— 其他格式不发送，显式传入会被拒绝；文本长度不做本地校验，超长由上游拒绝。`text` 可插入 22 种语气词标签，如 `(laughs)`、`(sighs)`、`(breath)`。
> seed-tts 的 `audio_format` 只有 `mp3` / `pcm` / `ogg_opus`，`sample_rate` 只能取 8000/16000/22050/24000/32000/44100/48000，`ogg_opus` 固定 48000（缺省时自动用 48000），`pcm` 不接受 `bitrate`；文本上限 10 万字符。`validate_only` 会把不支持的格式改回 `mp3`、采样率/码率改到最近的合法值，并写进 `corrected_args`。
> **默认输出 mp3**：`audio_format` 的字段描述要求模型只在用户明确要求时才换格式。
> seed-tts 的下载链接有效期 **1 小时**（音频在服务端保留 7 天，过期后再查一次 `task_status` 即可拿到新链接）；`expires_at` 优先取上游的 `urlExpireTime`。

**选音色：`list_voice_profiles`。** 返回每个音色的 `voice`（原样填进 `generate_audio.voice`）、`label`（仅展示，不能当 voice 传）、`languages`（语言代码，如 `zh` / `yue` / `en-US` / `pt-BR`）、`gender`（`male` / `female` / `neutral` / `unknown`）、`age`（`child` / `young` / `middle_aged` / `senior`）、`tags`（风格特质与适用场景）、`model_ids`（哪些模型接受它），有的还带 `description`（音色描述）和 `accent`（语言代码表达不了的口音），模型默认音色另带 `default: true`。音色数据来自平台的 `model_audio_voices` 导出。筛选参数：

- `language` —— 任意常见写法或代码：`中文`、`English`、`英文`、`粤语`、`ja`。按子标签前缀匹配，`English` 同时覆盖美式/英式英语；粤语是独立的 `yue`，查 `中文` 不会返回粤语音色。写法不认识会直接报错并列出可用语言。
- `gender` —— `male` / `female` / `neutral`（非人声）。性别尚未核对的音色（`unknown`）照常列出，但不会被任何性别筛选返回。
- `age` —— `child` / `young`（青年）/ `middle_aged` / `senior`。
- `query` —— 空格分隔、每个词都须命中音色名、id、标签、描述、口音或语言名（所以 `磁性`、`沙哑` 这类音色特质也能搜到）；`男声` / `女声` / `male` / `female` 这类词按性别筛选处理，而不是子串匹配（否则 `male` 会命中所有 `*_female_*`）。
- `model_ids` —— 只看某些模型的音色；点名一个没有音色表的模型会报错，而不是返回空列表。

`catalog_version: 4` 起单条音色的 `language`（字符串）改为 `languages`（代码数组），并新增 `gender`；`5` 起新增 `age`、`description`、`accent`。
> `gpt-image-2`、`nano-banana-2`、`nano-banana-pro` 不支持，传入会被忽略。
> 若仍在 `model_specific` 中显式传 `watermark`，会覆盖通用参数（合并发生在最后）。

> `n`（出图数量）同样是通用参数（`-n`，service 层 `n=`，1-15）。出**连贯组图**的是 tasks 含
> `multi_image_group` 的模型：`doubao-seedream-*`（自动设置
> `sequential_image_generation=auto` + `max_images=n`）与 `wan2.7-image`（自动设置
> `enable_sequential=true` + `n`，**上限 12**，超出在发请求前被拒）。`cf-image-2` 按 `n` 出 1–10 张**互相独立**的图
> （不是组图任务）。**其余模型（`doubao-seedream-5-0-pro`、`doubao-seedream-5-0-flash`、`nano-banana-*` 等）传 `n>1`
> 不报错，`n` 被忽略、payload 里不带任何组图字段，只回一张图**（包括 `layer_decomposition` 分层拆解）。
> 两家的 `n` 都是**上限而不是张数**：出几张由模型决定，少于 `n` 是正常结果，结果回来之前
> 不要向用户承诺具体张数。`resolution` 现已开放 `1080p`（WAN 2.0 / Seedance 1.5 Pro /
> HappyHorse 支持，HappyHorse 会自动大写为 `1080P`；**WAN 2.0 Fast 文生视频不支持 1080p，仅 480p/720p，
> 带首帧/参考媒体的 i2v 场景才放行**），`duration_seconds=-1` 表示由模型自选时长，**仅 Seedance 系列（`doubao-seedance-*`、
> `wan-video`、`wan-video-fast`）接受；其他模型必须写明秒数**，传 `-1` 会被拒绝，报错里给出该模型可用的秒数范围。
> `duration_seconds` 的 schema 范围是 4–30，但 30 秒**只有 `doubao-seedance-2-5` 支持**；WAN 2.0 /
> Seedance 2.0 系上限 15 秒，Seedance 1.5 Pro 上限 12 秒，超限由对应模型的 `supports()` 在发请求前拒绝。
> 分辨率同理是逐模型的：`doubao-seedance-2-5` / `-2-0-fast` / `-2-0-mini` **只支持 480p/720p**，
> 传 `1080p` 会在发请求前被拒绝（需要 1080p 用 `doubao-seedance-2-0` / `wan-2-0`）。

> **Seedance 2.5 的 `omni_reference_task_type` 由服务端推导，调用方通常无需关心。** 2.5 把全模态参考
> 任务（带 `reference_images` / `reference_videos` / `reference_audios`）细分为参考生视频、视频编辑、
> 视频延长：编辑要求 `aspect_ratio="adaptive"` + `duration_seconds=-1`，延长要求 `aspect_ratio="adaptive"`，
> 两者都要至少一个参考视频。服务端在**正式提交时按最终参数**决定 payload 里发什么：无参考视频或 ratio
> 非 `adaptive` → `reference`；其余 → `auto`（模型按提示词判定）；文生视频、首帧/首尾帧不发。
>
> - **HITL 卡片**：`validate_only` 返回的 `payload.omni_reference_task_type` 只是按当前参数的预览，
>   **不在 `corrected_args` 里，不要回填**。用户在卡片上改了 ratio/duration，直接用改后的参数提交即可，
>   服务端会重新推导。
> - **想明确做编辑/延长**：传 `model_specific={"omni_reference_task_type": "edit"}`（或 `"extend"`），
>   并按上面的约束设置 ratio/duration。`validate_only` 会在 `corrected_args` 里给出需要改的值；
>   与最终参数冲突的声明会在发请求前以 `invalid_params` 拒绝。**不要把 preview 里的推导值抄进
>   `model_specific`** —— 那会把它冻结住，用户随后修改 ratio 时提交就会失败。
> - 默认参数（`aspect_ratio="adaptive"`、`duration_seconds` 不传 = `-1`）与三种子任务都兼容，是
>   不确定意图时最稳的写法。
> - **异步失败**：任务创建后，上游仍可能判定子任务与参数/意图不符，报 `InvalidParameter.TaskTypeConstraint`
>   或 `InvalidParameter.TaskTypeMismatch`。这两种会以 `error_type: "invalid_params"`（`retryable: false`）
>   返回，`message` 先给上游原文，再给具体改法。**不要原样重试**，按提示改 ratio/duration 或改写提示词后
>   用新的 `request_id` 重新提交。

> **视频 `resolution` 的默认值是「不传」（2026-09-07 起）。** 统一枚举现在是
> `480p / 720p / 768p / 1080p / 2k / 4k`，schema 默认值是 `None` —— 不传时各模型用**自己**的默认档
> （除 `MiniMax-H3` / `minimax-turbo-h3` 为 `768p` 外都是 `720p`）。这不是省事，是因为 `resolution` 会参与 `supports()`
> 筛选：写死一个全队默认值，等于让不提供该档的模型被一个你根本没提的参数挤出 `model="auto"`。
> **所以：需要哪一档就显式传哪一档，不需要就别传** —— 传了会同时缩小可选模型集合。
>
> `MiniMax-H3` 支持 `480p` / `768p` / `2k` 三档；其中 `2k` 为它独有，`768p` 只有它和 `minimax-turbo-h3` 提供，`720p` / `1080p` 不支持。
> `minimax-turbo-h3`（MiniMax H3 Turbo，`MiniMax-H3` 的降级版，接口相同）只有 `480p` / `768p`（不支持 `2k`），
> 其余参数约束与 `MiniMax-H3` 一致；它不是任何档位的 `auto` 默认落点。
> 从前它们是靠「传 720p/1080p、内部翻译成 768P/2K」实现的，也就是说要 720p 的调用方被静默按
> 768P 计费；现在原生档位是一等取值，原样上行（只做大写）。输入视频 / 输出视频分别按秒计费：
> 480P 为 0.1 元、768P 为 0.2 元、2K 为 0.5 元；输入图片则分别为 0.04 / 0.08 / 0.1 元每张（前 5 张免费）。
> 480P 的 0.1 元/秒是全队按秒计费里最便宜的一档，因此本模型的 `cost_tier` 是 1。
>
> 向不支持某档的模型传该档，正式调用会在发请求前被拒；`validate_only=true` 则不报错，而是在
> **可灵（`kling-video-o1` / `kling-v3-omni`）的 `with_audio` 永远出现在 `corrected_args` 里**，
> 无论取值是 true 还是 false。它在这两个模型上映射为真实请求字段 `sound`（万相 2.6/2.7、
> HappyHorse 压根不发这个字段）。上游 `sound` 默认 `off`，统一 Schema 却默认 `with_audio=true`
> 且总会发送，所以起决定作用的是一个与模型自身相反的静默默认值。
> 源视频原声另由 `video_list[].keep_original_sound` 控制（经 `model_specific`）。要向人展示审批卡的宿主，请把
> 这一行显示出来，并按 `{**原参数, **corrected_args}` 原样回传：否则卡片上根本没有音频这一
> 行，人批准的是一条自带配乐的片子。这是**钉住**而不是纠正，值没有被改过。

> **`generate_audio` 不传 `voice` 时，`corrected_args` 会给出实际使用的默认音色**
> （seed-tts 为 `zh_female_xiaohe_uranus_bigtts`，MiniMax HD / Turbo 为 `male-qn-qingse`；
> `model="auto"` 时是路由到的那个模型自己的默认音色，与 `model` 一起给出）。审批卡请把它显示
> 出来，并按 `{**原参数, **corrected_args}` 原样回传，正式调用用的就是被批准的那个声音。
> 显式传入的 `voice` 不会被替换，只会去掉首尾空格。

> `corrected_args` 里给出**不高于请求值的最近一档**（`768p` → `720p`，`2k` → `1080p`，
> `doubao-seedance-2-0-fast` 这种没有 1080p 的则 `2k` → `720p`），直接
> `{**原参数, **corrected_args}` 覆盖后重发即可。反过来，向 `MiniMax-H3` 传它没有的档
> （720p/1080p）会回退到不高于请求值的最近一档（分别为 `480p` / `768p`）。**不传 `resolution` 时，`corrected_args` 也会给出该模型实际使用的默认档**
> （2026-11-02 起，例如 MiniMax-H3 为 `768p`，多数模型为 `720p`），见下文「输出规格总是钉死」。
>
> **画幅比例按模型限制（2026-10-09 起）。** `list_models` / `list_model_profiles` 对有限制的模型返回 `aspect_ratios`；
> 没有这个字段表示接受全部比例，视频模型总是接受 `adaptive`。正式调用向不支持的模型传比例会在发请求前被拒，
> `model="auto"` 会绕开它；`validate_only` 在 `corrected_args` 里给出该模型**形状最接近**的比例（如 Nano Banana 上
> `3:2` → `4:3`，Seedream 上 `3:1` → `21:9`）。以前 Seedream 与万相 2.7 图像会把 `9:21` / `3:1` / `1:3` 静默画成正方形，
> Nano Banana 会把不支持的比例直接发给上游，现在都改为明确拒绝。`model="auto"` 的预检只有在没有任何模型原样接受时，
> 才会选一个需要纠正的模型。
>
> **上游没有 `adaptive` 的模型，预检会把它钉成实际下发的比例（2026-10-21 起）。** `adaptive` 是统一 Schema 的
> 默认值，各模型自行解释：Seedance 系、MiniMax-H3 参考生视频原样下发；万相 i2v / videoedit、HappyHorse i2v /
> video-edit 不发比例，由输入素材决定；其余模型上游没有这个取值，会换成一个具体比例。后一种情况 `validate_only`
> 一律在 `corrected_args` 里给出 `aspect_ratio`：可灵 O1 / V3 Omni 与 Grok 两款 `16:9`（以前静默替换、不报告），
> 万相 2.6 / 2.7 t2v / r2v 与 HappyHorse t2v / r2v 早已如此。所以审批卡不会再显示「adaptive」却产出横屏 ——
> 竖屏素材请显式传 `9:16`。`tool_param_constraints.json` 同步：这些模型的 `aspect_ratio` 选项里去掉了 `adaptive`，
> 可灵收窄到 `1:1` / `9:16` / `16:9`，`wan2.7-videoedit` 不再有默认值（不填 = 沿用源视频比例）。
>
> **视频新增 `4:5` / `5:4` / `9:21` 三个比例（2026-10-21 起）。** 目前只有 HappyHorse t2v / r2v 支持（其 API 的
> `ratio` 枚举）。其他视频模型都声明了各自的 `aspect_ratios`（Seedance 系、MiniMax-H3、Grok、`cfdream/minimax-h3*`
> 仍是原来的 6 个），正式调用会在发请求前拒绝，`model="auto"` 会路由到 HappyHorse，`validate_only` 对点名的模型
> 给出形状最接近的比例（`4:5` → `3:4`、`5:4` → `4:3`、`9:21` → `9:16`；可灵只有三个比例，`4:5` / `5:4` → `1:1`）。
>
> **封闭取值的拼写无所谓（2026-09-30 起）。** 大小写、首尾空格不影响：`480P` / `2K`（视频）、`2k` / `1.5k`（图片）、
> `Fast`、`MP3`、`Happy`、`Female`、`model="minimax-h3"` 都会折成规范写法；画幅比例的 `16：9`（全角冒号）、`16/9`、
> `16x9` 也按 `16:9` 处理。`validate_only`、正式调用、Agent SDK 与 CLI 行为一致；只有不在枚举里的值（如 `360p`、
> `16:10`）仍报参数错误。`voice` 例外：音色 id 必须原样复制。

> **首帧与参考素材不能同时给（MiniMax-H3 / Seedance / HappyHorse）—— 这是参数约束，不是任务做不到。** 服务端不会替你把 `first_frame`
> 改成 `reference_images` —— 首帧是视频原样的开场画面，参考图只提供主体、场景由 prompt 重新构图，两者生成的是不同的视频。
> 报错（`… is mutually exclusive with … as parameters on this model; the request itself is still achievable.`）
> 给出三条具体改法，按 prompt 的意图选一条：① 图片是人物/主体 → 移入 `reference_images`、删 `first_frame`；
> ② 图片要原样开场、其余参考可以不要 → 保留 `first_frame`、删掉 `reference_*`（删 `reference_audios` 就没有对口型了）；
> ③ 图片要作开场/结尾画面、其余参考也要保留 → 改用报错里点名的、能同时接受首帧与参考素材的模型（如可灵 `kling-v3-omni` /
> `kling-video-o1`、`wan2.7-r2v`；列表从注册表实时探测，Grok 那种首帧只是参考图数组第一项的模型不算），或者把这张图也放进
> `reference_images`、在 `image_refs` 里起名，prompt 写「以 [[名字]] 作为视频首帧」（由提示词还原，接近但不保证逐像素一致）。
> 当前模型走不了的那条会直接指名要换的模型（如 HappyHorse 的 `happyhorse-1.0-r2v` / `happyhorse-1.0-i2v`）。
> **不要据此告诉用户「模型不支持」**：用户给了多张参考、又说其中一张作首帧，路线 ③ 就是答案（2026-10-27 起）。
> **prompt 里用 `[[...]]` 点名首/尾帧、同时又带了参考素材时，服务端会自动矫正**：把帧移到 `reference_images` 最前、帧的值作为
> `image_refs` 里的名字，`validate_only` 的 `corrected_args` 会给出 `first_frame: null` 与新的 `reference_images` / `image_refs`，
> 照常合并即可。只有一个首帧、没有其他参考时不会矫正（报错会说明帧不能用 `[[...]]` 点名）。
> 选模型时用 `list_model_profiles(required_tasks=["framed_reference_video"])`：所有声明 `reference_to_video` 且接受
> `reference_images` 的模型都声明了这个任务（原生同时接受首帧与参考的模型精确保留首帧，其余靠提示词近似还原）。

> **`reference_audios` 在不同模型上用途不同，选模型前先看 `inputs`（2026-10-09 起）。**
> `list_model_profiles` 给每个视频模型返回 `inputs`：它接受哪些素材槽、每槽最多几个，以及音频的
> `role`（图片与理解模型同样返回 `inputs`：参考图上限，读区域的模型另有 `regions.max_per_image`）。不在 `inputs` 里的槽，该模型不接受。音频有三种 `role`：
>
> | `role` | 含义 | 模型 |
> |---|---|---|
> | `driving` | 这段音频**原样**作为成片音轨，画面（口型、节奏）跟着它走 | `wan2.6-t2v`、`wan2.6-i2v`、`wan2.7-t2v`、`wan2.7-i2v` |
> | `voice` | 音色样本，绑定到某个参考素材；模型用这个声音说新的台词，不播放原录音 | `wan2.7-r2v` |
> | `reference` | 由 prompt 决定怎么用（背景音乐、模仿音色、参照节奏），**不保证**原声保留、口型对齐 | Seedance / WAN 2.0 系、`MiniMax-H3` |
>
> 用户给的是一段**语音**、要求「让人把这段话说出来」，就用 `required_tasks=["audio_driven_video"]`
> 找模型 —— 它只返回 `role: driving` 的模型。用 `reference` 模型做这件事也会成功、也会计费，
> 但得到的是一条口型对不上、甚至听不到原声的视频。只是拿一段音乐当背景，`reference` 模型就够了。
>
> 用户给的语音只是**音色样本**、台词另有脚本（「小姚的声音用这个，台词是……」），就用
> `required_tasks=["voice_reference_video"]`（`wan2.7-r2v`、Seedance 2.0 / fast / mini / 2.5、`MiniMax-H3`、`cfdream/minimax-h3-r2v`）—— 它绝不会返回 `driving` 模型（那会把样本原样播出来）。
> 台词写进 `prompt`，样本放 `reference_audios`，与说话角色的参考图同序。
> `standalone: false` 表示音频不能单独传，至少还要带一张图或一段视频。
>
> `reference_to_video` 从此只表示「图像或视频参考」，不再包含音频：Kling、Grok、HappyHorse 等模型
> 也属于这个任务，但它们根本不收音频。
>
> **`reference_videos` 同样有 `role`**：`reference` 表示由 prompt 指挥的参考素材（会编辑、延长的模型上，prompt 也可以
> 让它成为被编辑的那段）；`source` 表示它**永远**是被编辑或续写的那段视频（`wan2.7-i2v` 把它当作续写起点
> `first_clip`，`wan2.7-videoedit` / `happyhorse-1.0-video-edit` 把它当作源视频）。想「参考这段视频的运镜重新拍」，
> 不要选 `source` 模型 —— 它会直接续写或改动你给的那段。`model="auto"` 在只给参考视频时会优先 `reference` 模型。
>
> **`role` 的含义随目录一起返回：`input_roles`（2026-10-21 起）。** `list_model_profiles` 的返回在
> `task_catalog` 旁新增 `input_roles: {槽: {role: 说明}}`，只列本次结果里出现过的 role（与 `task_catalog`
> 只列可见任务同理），每行仍只写取值。起因：agent 只看到 `role: reference`，把它读成「不能编辑」，于是做
> 「把视频里的人换成参考图角色」时只给了 `source` 编辑模型和「重做首帧再图生视频」两条路，漏掉了 Seedance 系
> 「参考视频 + 编辑类 prompt」这条 —— 而它恰好最能保留原片的机位、时长与画幅。新增字段，向后兼容。
>
> **Seedance 系的 `video_edit` 参数模板（2026-10-21 起）。** `list_model_profiles(required_tasks=["video_edit"])`
> 现在给 `doubao-seedance-2-5`、`doubao-seedance-2-0` / `-fast` / `-mini`、`wan-video` / `wan-video-fast` 返回
> `task_parameters.video_edit`：`call_template`（2.5：`aspect_ratio: adaptive` + `duration_seconds: -1`，二者都是
> 编辑的硬性条件，改成具体比例就变成参考生视频；2.0 系：`aspect_ratio: adaptive`）、`requirements`（至少一个
> `reference_videos`，2.5 源视频 4–30 秒；prompt 用 `[[handle]]` 点名被编辑的视频和替换用的图，写编辑动词，并写明
> 哪些不变）与 `notes`。MiniMax-H3 暂无模板。
>
> **Kling 的视频编辑开关与声音（2026-10-22 起）。** 可灵 O1 / V3 Omni 新增两个 `model_specific` 字段：`refer_type`
> （`feature` / `base`，`base` = 这段参考视频就是被编辑的源视频）与 `keep_original_sound`（`yes` / `no`，也接受布尔），
> adapter 把它们写进由 `reference_videos` 生成的每个 `video_list` 项，不再需要用 `model_specific.video_list` 整体覆盖、
> 重复写一遍 URL（旧写法仍可用，但不能与这两个字段同时出现）。`base` 要求恰好一段参考视频；**只要有参考视频，图片就只能作参考图**
> （`reference_images`），带首帧 / 尾帧会被拒绝，参考视频 + 参考图照常放行。均在发请求前本地拒绝。`video_edit` 模板随之覆盖两款可灵：`model_specific: {refer_type: base}`。另外，**带参考视频时 `sound` 只能为
> `off`**（上游报 `sound must be off when video_list is provided`）：`with_audio` 默认 `true`，所以不拒绝，而是一律下发 `off`、
> `validate_only` 把 `with_audio` 钉成 `false`；想保留源视频原声请用 `keep_original_sound`。

> **`list_models` 的 `capabilities` 字段已改名为 `tasks`（2026-10-09）**，取值换成与 `list_model_profiles` 相同的
> canonical task（如 `multi_modal_reference` → `reference_to_video`、`audio_generate` → `synced_audio_output` 或
> `audio_driven_video`、`region_understand` → `region_understanding`；旧的 `web_search` 已不再对应任何任务，见下），视频模型
> 另带 `inputs`。按旧字段名解析 `list_models` 的脚本需要跟着改；`list_model_profiles` 的返回结构不变。
> 拒绝理由里的模型名一律是对外的 `model_id`，不再出现内部目录名。
>
> 只描述素材形状的「场景」任务（`text_to_video` / `image_to_video` / `first_last_frame` / `reference_to_video`、
> `text_to_image` / `image_to_image` / `multi_image_fusion`）与模型的本地校验**严格一致**：声明了就一定接受这种请求，
> 接受这种请求就一定声明了。按这些任务筛选得到的就是全部可用模型，不会漏。CF Image 2 与 Nano Banana 系列
> 因此新增了 `multi_image_fusion`（它们一直接受多张参考图）。
>
> **`list_models` 与 `list_model_profiles` 的每一行完全相同**，`list_models` 只多一个 `is_async`。`list_models` 是运维/调试
> 视图，给 agent 选模型请用 `list_model_profiles`（支持按任务过滤，并给出参数模板）。
>
> **视频模型新增 `outputs.audio`**（`list_models` / `list_model_profiles` 均返回）：`always` = 成片一定有声，
> `with_audio=false` 关不掉；`switchable` = `with_audio` 决定有无声音；`never` = 无声；没有这个字段 = 文档未说明
> （如编辑模型，声音跟随源视频）。`synced_audio_output` 与它严格一致，因此可灵、cfdream H3、Grok、万相 2.6/2.7
> 的 t2v/i2v/r2v 新增了这个任务。需要无声成片时，应选 `switchable` 或 `never` 的模型。
>
> **`list_model_profiles` 的 `catalog_version` 升为 3**：`transparent_background` 改名为 `transparent_source_edit`
> （Seedream 5.0 Pro / Flash，编辑一张**本身已带透明通道**的图并保留透明）。旧 id 字面上就是「透明背景」，agent 拿它去找
> 「生成一张透明底的图」，落到了需要透明原图的编辑模式上；新生成透明底图是 `transparent_output`（CF Image 2.5 Sunburst /
> Flare）。仍以 `required_tasks` 传 `transparent_background` 会得到参数错误；缓存了旧 id 的筛选条件请改成两者之一。
>
> **`list_model_profiles` 的 `catalog_version` 升为 2**：删除了 `web_grounded_generation`、`tool_calling`、`visual_agent`
> 三个任务（没有任何工具参数能触发，按它们筛出模型也无法在调用里用上），以及 `image_reasoning`、`long_context`、
> `long_video_understanding`、`long_document_understanding` 四个只描述模型素质的理解类任务（所有视觉模型声明相同，
> 没有区分度；按深度选模型用 `analysis_depth`）。仍以 `required_tasks` 传这七个 id 会得到参数错误。需要上游联网搜索时，可在支持的模型上通过 `model_specific` 传上游的 `tools` 字段，参数见模型卡。

> **`model="auto"` 现在选谁（图片）**：`balanced` 和 `best` 都是 `cf-image-2`；
> `fast` 是 `doubao-seedream-5-0-flash`（1K/1.5K/2K、单图），它被参数排除时会按能力与档位继续选型；
> `best` 被排除时退到 `cf-pro`。
> 中文 prompt 仍偏向 Seedream 家族，但那是**分数**上的偏向，压不过 `balanced` 的声明默认，
> 只在声明默认出局后才决定次序。
> **`cf-image-2` 的多图输出**：支持 `n=1`–`10`，并把它原样传给上游；`n` 是返回张数上限，模型可能少于请求值。
> Seedream 的 `n` 同样是组图张数上限。
> **视频**：`balanced` 是 `MiniMax-H3`，`fast` 是 `doubao-seedance-2-0-fast`，
> `best` 是 `doubao-seedance-2-5`（30 秒单段直出、最多 50 个参考素材、多语种旁白）。
> 三档各有各的落点：日常请求想要的模型，未必是点名要快时想要的那个。被参数排除时
> 才轮到别的模型 —— 例如 720p / 1080p（它支持 480p/768p/2k）或超过 15 秒都不在 `MiniMax-H3`
> 的能力内，`balanced` 会自动退到 `doubao-seedance-2-0-fast`。**不传 `resolution` 时不会发生这种
> 排除**：那时每个模型用自己的默认档，`MiniMax-H3` 用 768p。
> 这些落点由 `adapter.yaml` 的 `default_for` / `auto_priority` / `quality_rank` 声明，
> 不是硬编码的名单，也不再像从前那样由 `adapter_id` 的字母序决定（那会让 auto 恒选
> 族里最老的模型）。真正跑了哪个，永远以返回的 `model_used` 为准。

> `quality_tier`（fast/balanced/best）**不只是 `model="auto"` 的路由偏好**：部分模型的 adapter
> 会把它映射进真实请求，选定模型后依然生效——`cf-image-2` 映射为 API 的 `quality`
> （`fast`→`low`、`balanced`→`medium`、`best`→`high`，默认 `balanced` 即 `medium`），
> 可灵 `kling-video-o1` / `kling-v3-omni` 映射为 `mode`（`best`→`pro`，其余 `std`）。
> 其余模型选定后忽略该参数。需要绕过映射时用 `model_specific`（最后合并，可覆盖）。

> **图片的 `resolution`（1K/2K/3K/4K）与视频不同：不做本地取值校验。** 统一 Schema 的取值集比
> 单个模型宽，超出的值会原样上行、由上游 API 拒绝并回传原始报错。已知差异：`cf-image-2`
> （GPT Image 2）只有 1K/2K/4K 三档，传 `3K` 会被上游拒绝；它的 `aspect_ratio` 也没有 `21:9`。
> 分辨率直接影响计价（`cf-image-2` 三档分别为 0.105 / 0.16 / 0.21 元每张），需要哪档就显式传哪档。

> **Seedream 系列与 `wan2.7-image` 是例外：档位在本地校验。** Seedream 5.0 Flash 按上游示例原样上行
> `size: "2K"`；其余 Seedream 与 `wan2.7-image` 上行精确像素。各家族支持的档位不同
> （`doubao-seedream-5-5`、`5-0-pro` 与 `5-0-flash`：1K/1.5K/2K；`5-0-lite` 与 `4.5`：2K/3K/4K；`4.0`：1K/2K/3K/4K），
> 超出的档位由 `supports()` 直接拒绝而不是静默降档——`validate_only` 会在 `corrected_args`
> 里给出最接近的可用档位，`model="auto"` 则会绕开不支持该档的模型。adapter 把
> （`resolution`, `aspect_ratio`）查成一个精确的 `宽x高` 送上游，因此 `aspect_ratio` 在
> 每一档都真实生效。注意 Pro 的 1.5K：官方称它与 1K 同价且效果更好，但那个等价只在上行
> **档位名**时成立；发像素后可能按上一档计费。要保 1K 价就传 `1K`。

> `wan2.7-image` 走同一条路，只是像素表是**算出来的**而不是抄来的：官方只公布了每档的总像素
> 预算（1K = 1024x1024，2K = 2048x2048）和全场景区间 [768x768, 2048x2048]，adapter 取满足预算
> 的最大整数倍，宽高比因此是精确值。它只有 1K / 2K 两档（4K 只有 pro 版的文生图有），其余档位
> 由 `supports()` 拒绝、`validate_only` 在 `corrected_args` 里给出最接近的可用档。
> 注意分隔符是 `宽*高` 而不是 Seedream 的 `宽x高`。另有一个后果值得知道：上行档位名时，上游会把
> 输出**按最后一张输入图片的宽高比**缩放，而发像素则由 `aspect_ratio`（默认 `1:1`）说了算——
> 编辑一张 16:9 的图也会得到 1:1。想把画幅交还给模型，用
> `model_specific={"parameters": {"size": "2K"}}` 覆盖回档位名（该模型的 `model_specific`
> 对 `parameters` 做深合并，不会把整个对象替换掉）。

### 视觉理解（图像理解 / 图像推理 / 视频理解）

```bash
# 图像理解 / 推理（可传多张图，模型联合推理）
cfgpu understand "描述这张图片，并指出其中的异常之处" \
  --model qwen-3-6-plus -i https://example.com/a.jpg

# 视频理解（单个公网视频链接）
cfgpu understand "详细描述视频内容，并列出关键事件的时间线" \
  --video https://example.com/clip.mp4

# 纯文本对话（不传媒体）；--system 自定义系统提示，--metadata 额外打印 usage
cfgpu understand "用一句话解释相对论" --system "你是物理学教授" --metadata
```

> `understand_vision` 走 OpenAI 兼容的 `/model/v1/chat/completions`，**同步返回文本结果**（不是媒体文件）。
> stdout 输出回答文本（`message.content`），stderr 输出 id / model；Thinking 模型的推理过程（`message.reasoning_content`）也打到 stderr，`--metadata` 额外打印 usage。
> 与 `generate_*` 不同，understand 结果没有 `urls`，因此不带 `artifact` 标记。

### 异步工作流（--no-wait）

```bash
# 立即返回 task_id（不等待）
TASK=$(cfgpu generate video "..." --no-wait)
echo "task: $TASK"

# 查询状态
cfgpu task status $TASK

# 等待完成（阻塞，带进度显示）
cfgpu task wait $TASK --timeout 600
```

### 查看模型

```bash
# 列出所有模型（表格）
cfgpu models list

# 只看视频模型
cfgpu models list --task-type video

# 输出 JSON（含所有字段：tasks、inputs，视频模型另有 outputs）
cfgpu models list --json

# 查看某个模型的详细说明（markdown）
cfgpu models card wan-2-0-fast
cfgpu models card doubao-seedream-5-0-lite
```

### Pipe 友好

stdout 只输出 URL，stderr 输出进度和元数据：

```bash
# 直接用 open 打开生成的图片（macOS）
cfgpu generate image "a red panda" | xargs open

# 下载到本地
cfgpu generate image "..." | xargs -I{} curl -o output.jpg {}

# 批量生成
for prompt in "sunrise" "sunset" "noon"; do
  cfgpu generate image "$prompt" >> urls.txt
done
```

---

## 返回值格式

所有模型（图片/视频、同步/异步）的生成结果都经过 `NormalizedResult` 统一化，无论底层 API 响应格式如何，最终返回结构一致。

| 字段 | 类型 | 默认返回 | 说明 |
|------|------|:--------:|------|
| `urls` | `list[str]` | ✓ | 生成的资源 URL 列表 |
| `expires_at` | `str \| null` | ✓ | URL 过期时间（ISO 8601），通常 24 小时后失效 |
| `inline_media` | `list[object]` | ✓（有才出现） | **内联产物**：部分模型不给下载链接，直接把媒体内容返回（目前仅 MiniMax 语音）。每项为 `{data, mime_type, filename}`，`data` 是 base64 编码的文件内容，可直接解码落盘。**`audio_format="pcm"` 时例外**：`data` 是无文件头的裸采样（16-bit 小端），`mime_type` 为 `audio/pcm`，并额外带 `sample_format: "s16le"`、`sample_rate`、`channels`（取自上游返回的实际值）—— 不按这三项包装（如加 WAV 头）就无法播放。此时 `urls` 为空数组 —— `inline_media` 就是本次产物本身，因此与 `urls` 同级、**不受 `return_metadata` 影响**；无内联产物的模型不会出现该字段。MCP 下它走 `structuredContent` 侧信道（不进模型上下文），见 §content / structuredContent 拆分 |
| `request_id` | `str` | ✓（传了才有） | 你在 generate_* 里传的那个值，原样回显。它**就是任务主键**，所以传了它的调用不会再拿到 `task_id`——见下方「单一句柄」 |
| `task_id` | `str` | | **仅当本次调用没传 `request_id` 时出现**：服务端为这一行生成的 id，作用与 `request_id` 完全相同（拿它调 `task_status` / `task_wait`）。它**不是**上游服务自己的任务 id，那个是内部字段，任何返回里都不出现 |
| `model_used` | `str \| null` | | 实际使用的模型公开标识（`model_name`，与 `list_models()`/`model` 参数同一套 id 空间；从不是内部的 `cfgpu_model_id`）。`model="auto"` 时尤其有用——可据此得知 router 实际选中的模型 |
| `aspect_ratio` | `str \| null` | | 本次输出的宽高比。**优先取 API 响应实际返回的 `ratio`**（部分模型如 WAN 会回传解析后的真实比例，请求传 `adaptive` 时尤其有用）；API 未回传时兜底为本次请求的 `aspect_ratio`。便于客户端无需保存原始参数即可得知所用宽高比 |
| `seed` | `int \| null` | | 部分模型返回的种子值 |
| `usage` | `object \| null` | | 原样保留 API 返回的 `usage` 对象。不同 API 的计费方式与结构各异（如 `total_tokens` / `totalTokens` / `completionTokens` 等），故不做归一化；API 未回传时为 `null`。**例外：可灵（`kling-video-o1` / `kling-v3-omni`）与 Grok（`cf-imagine-video` / `cf-imagine-video-1.5`）按秒计费但响应里没有 `usage` 对象**，计费数值散落在可灵的顶层 `seconds` / `size`、Grok 的 `data.videoLength` / `data.resolutionName`，故由 adapter 组装为 `{duration, sr, ratio}`（与万相 / HappyHorse 的按秒计费字段同形）；**CF Image 2 / 2.5 Sunburst / 2.5 Flare** 依次读取 `data.result.tokenUsage`、`data.result.tokenBillingSettlement.estimateTokens`、`data.token_billing_settlement.estimate_tokens`，原样作为 `usage` 返回（`{textInputTokens, imageInputTokens, imageOutputTokens, totalTokens}`）—— 详见下方说明 |
| `payload` | `object` | ✓ | **真实发送给该模型专属 API 的请求体**（即 `adapter.build_payload(req)` 的产物，而非通用工具入参）。便于 agent 看到底层 API 实际收到的字段（含 `cfgpu_model_id`、各模型私有字段等）。**始终返回，不受 `return_metadata` 影响**。内部用于异步轮询回显的 `_requested_aspect_ratio` 键不会出现在此 |

未标记"默认返回"的字段需加 `return_metadata=True` / `--metadata` 才会出现。

> **`usage` 与计费**：视频模型分两种计费口径 —— Seedance / 万相 2.0 家族**按 token** 计费，读 `usage.totalTokens`；万相 2.6 / 2.7、HappyHorse、可灵、Grok**按秒**计费且单价随输出分辨率分档，读 `usage.duration`（计费时长，秒）与 `usage.sr`（分辨率短边，如 `1080`）。万相 / HappyHorse 上游直接回传 `usage`，原样透传；可灵与 Grok 的任务响应里没有 `usage`，由各自 adapter 组装出同形的 `{duration, sr, ratio}`，三项都取不到时（如任务尚在排队）`usage` 为 `null`，而不是一个全空的记录：
>
> - **可灵**：从顶层 `"seconds": "5"` / `"size": "1920x1080"` 组装出 `{"duration": 5, "sr": 1080, "ratio": "16:9"}`。`duration` 转为数字（视频编辑任务时长跟随源视频、响应无 `seconds`，则退回 `taskResult.videos[0].duration`），`sr` 取**短边**（分辨率档位按短边划分，竖屏 1080x1920 与横屏 1920x1080 同档），`ratio` 由 `size` 反查得出（可灵只回传像素 `size`，不回传 `ratio`）。
> - **Grok**：从 `data.videoLength` / `data.resolutionName` / `data.aspectRatio` 组装出 `{"duration": 10, "sr": 720, "ratio": "16:9"}`。`duration` 取 `videoLength`（字符串形式转为数字），`sr` 由分辨率档位名解析（`"720p"` → `720`），后两者响应常为 `null`，此时对应项为 `null`（结果顶层的 `aspect_ratio` 另有兜底，退回本次请求值）。

> **视觉理解（`understand_vision`）的返回结构不同**：它返回的是文本而非媒体，沿用 chat-completion 结构 —— 结果顶层为 `id`（响应 id `chatcmpl-...`）、`model`（实际模型）、`message`（assistant 消息：`{role, content}`，回答在 `content`；Thinking 模型额外带 `reasoning_content` 推理过程）、`payload`（真实 API 请求体）、`references`（本次分析的素材，见下）。`return_metadata=True` 时追加 `usage`（token 用量）。没有 `urls` / `expires_at` / `task_id`，因此也不带 `artifact` 标记。
>
> `references` 是被分析素材的统一清单，与模型无关，免得客户端按各模型的 `payload` 结构去翻：`[{slot, index, kind, ref, id?}]`，先 `images` 后 `video`、槽内按传入顺序、不去重（`images` 的 `index + 1` 即提示词里的「图N」）。`ref` 是**原样回显**的入参 URL（含签名 query，可按字符串相等对回）；`id` 是该项在 `image_refs` 中的句柄，非空才出现（`video` 没有句柄表，故无 `id`）。`regions` 不列入（它是图上的框，经 `image_index` 已可定位）。MCP 工具把它放进 `structuredContent`，不进模型上下文；预检（`validate_only`）和错误结果不带它。
>
> ```json
> {
>   "id": "chatcmpl-e08011aa8a004eadbb55a9ca23b76113",
>   "model": "qwen3.6-plus",
>   "message": {
>     "role": "assistant",
>     "content": "The video is a cinematic montage of fantastical creatures...",
>     "reasoning_content": "So, let's analyze this video. First, ..."
>   },
>   "usage": {
>     "prompt_tokens": 7749, "completion_tokens": 795, "total_tokens": 8544,
>     "completion_tokens_details": {"text_tokens": 419, "reasoning_tokens": 376},
>     "prompt_tokens_details": {"text_tokens": 25, "video_tokens": 7724}
>   },
>   "payload": { "model": "qwen3.6-plus", "messages": [ ... ], "stream": false },
>   "references": [
>     { "slot": "video", "index": 0, "kind": "video", "ref": "https://.../clip.mp4" }
>   ]
> }
> ```

> **`artifact` 标记（仅 Mode A / MCP 工具）**：`generate_image`、`generate_video`、`generate_audio`、`task_status`、`task_wait` 这五个 MCP 工具，当返回结果包含已生成的媒体（非空 `urls` **或** 非空 `inline_media`）时，会在结果顶层追加 `"artifact": true`，便于客户端快速识别"本次结果含可渲染产物"。这些工具成功时都返回同一套扁平结构，无产物的结果（如 `wait=False` 的 pending 响应、轮询中的 running 状态、错误 dict）不带此字段。两种产物形态同权：MiniMax 语音只有 `inline_media`、没有 URL，同样是一次成功的生成。
>
> **`inline_media` 走 structuredContent（仅 Mode A / MCP 工具）**：`generate_audio` / `task_status` / `task_wait` 的返回被拆成 LLM 可见的 `content` 与客户端可见的 `structuredContent`，`inline_media`（连同 `usage` / `payload`）只出现在后者 —— base64 音频数据对模型毫无用处，进上下文只会挤爆窗口。客户端从 `structuredContent.inline_media` 取数据落盘；模型那边靠 `content` 里的 `artifact: true` + `status: "succeeded"` + `note` 就知道生成已完成。Mode B / B2 / B3 / CLI 直连 service 层，不做拆分，`inline_media` 就在结果顶层。

> **`request_id`（调用方关联标识，可选，全模式生效）**：`generate_image` / `generate_video` / `generate_audio` 接受一个可选的 `request_id` 入参，服务端会将其**原样回显**在本次即时响应，以及之后由 `task_status` / `task_wait` 返回的最终 artifact / error 上（有值才出现，不传则响应结构完全不变）。用途——异步流程里 generate 与稍后返回 artifact 的 `task_status` / `task_wait` 分属**不同的 tool_call**，而 `task_id` 要等 POST 返回才有、同步模型更是没有 `task_id`；`request_id` 由调用方在**发起时**自选，从而在整条链路上提供一个稳定、可直接对应的关联键，用来把异步结果 / 失败 join 回原始请求。它绝不进入上游 API 请求体（`payload` 中不出现）。此回显在 service 层完成，故 MCP、Agent dispatcher、CLI 三种模式一致生效。仅可能异步的 `generate_*` 支持；`understand_vision` 恒同步、单次返回，无关联缺口，故不设此参数。
>
> **它同时是任务 id，这带来两条能力**，都建议主动利用：
>
> 1. **断点恢复。** 你传的 `request_id` **就是**任务主键，所以一次 generate 没能返回结果时（超时 / 断连 / 服务重启），直接 `task_status(那个 request_id)` 即可，不需要事先拿到过任何东西。
> 2. **重发即去重。** 同一个 `request_id` 再次提交不会二次计费：服务端撞到主键就返回既有任务——还在跑就让你接着查，已经跑完就直接把既有产物给你。**因此它必须每次调用一个、且在你这侧是持久化的**：如果你每次重试都现算一个新值，这条保护静默失效，症状是双份账单而没有任何报错。反过来，模型真想重画一张时应当用一个**新的** `request_id`，否则拿回的是上一张。

> **`caption`（产物标签，可选，全模式生效）**：`generate_image` / `generate_video` / `generate_audio` 接受一个可选的 `caption` 入参——一句人类可读的**短标签**（如 `"角色阿雅 第一版"` / `"封面图 v1"`），服务端同样**原样回显**在即时响应，以及之后由 `task_status` / `task_wait` 返回的最终 artifact 上。用途——客户端若自建素材台账（如 DeerFlow / cf-dream 把每个生成产物登记为可用短 id 引用的 **material**），不带标签的条目是无名的，只能在生成之后再花一次工具调用去补名字；把标签放在发起时携带即可省掉这一跳，而它随任务记录存储这一点，使**两段式**（`wait=False` → `task_wait`）也无需客户端自己维护 `task_id → 标签` 的映射。
>
> 三条约束：①它是**标签不是第二个 prompt**——写清主体与版本即可，不要复述生成 prompt；②超过 200 字符会被**截断而非报错**（标签不影响出图，为它失败一整次调用不划算）；③绝不进入上游 API 请求体（`payload` 中不出现），对生成结果零影响。与 `request_id` 的唯一差异在**失败路径**：错误结果带 `request_id`（关联标识正是用来把失败 join 回原请求的），但不带 `caption`——调用失败即没有产物可标注。

> **`label`（产物名字，可选，全模式生效）**：`generate_image` / `generate_video` / `generate_audio` 还接受一个可选的 `label`——产物的**展示名 / 文件名**（如 `"阿雅侧脸.png"` / `"cover_v1.png"`），回显机制与 `caption` 完全相同（即时响应 + 之后的 `task_status` / `task_wait`，存进任务记录故两段式也带得回来）。

> **为什么是两个字段而不是一个**：它们答的是两个读者。`caption` 是写给**模型**看的描述——它落在 agent 每轮重读的素材台账里，用来分辨哪条素材是哪条，所以需要能消歧（"角色阿雅 第一版, 侧脸"）；`label` 是写给**人**看的名字——宿主把它当作用户素材面板里的文件名，所以要短、要稳、不能含文件系统拒收的字符。一个字段兼不了两职：长到能消歧的描述做文件名很糟，短到能显示的文件名消不了歧。两者的**归属**也不同——宿主可以让 agent 随时改写 caption，而 label 是素材的出生名，合并就意味着一次无关的模型调用能改掉用户的文件名。

> 三条要点：①**保持名字的形状**——几个词，不要句子、不要 prompt 原文，长描述放 `caption`；②超过 100 字符**截断而非报错**（比 caption 的 200 短是故意的：这是文件名），服务端只做纯截断，**非法字符 / 后缀保留这类清洗归宿主**——只有它知道自己的存储规则；③两个字段**互不兜底**：只传一个绝不会替你编出另一个，回落策略归宿主（它才知道自己的台账要基名还是要描述）。失败路径与 `caption` 同理：错误结果两者都不带——调用失败即没有产物可命名。

> **建议每次都传 `label`**：不传时宿主只能拿不透明的生成 key 显示产物。但它在 schema 里是**可选**的，且刻意不改成必填——本服务器有多个消费方，新增必填参数对每一个都是破坏性变更，而漏传一次的代价是一整轮失败的调用，为一个装饰性字符串不划算。"要不要强制"是宿主自己的提示词该管的事。

> **`validate_only`（预检，可选，全模式生效）**：`generate_image` / `generate_video` / `generate_audio` / `understand_vision` 接受 `validate_only: bool = false`。置 `true` 时走**完全相同**的解析链路——Pydantic 校验 → 路由（`model="auto"` 在此解析成具体模型）→ `supports()` 逐参数校验 → 构建真实上游 payload——然后**在发出 POST 之前返回**。不创建任务、不生成、不计费、不写任务表。
>
> 返回：`{"validated": true, "model_used": "<具体模型>", "task_type", "is_async", "cost_tier", "speed_tier", "corrected_args": {...}, "payload": {<真实上游请求>}}`（Mode A 下 `payload` 随既有拆分进 `structuredContent`，不进模型上下文；`corrected_args` 留在 `content`，它是要照做的指令）。
>
> 用途——**给需要人工确认的调用方解决顺序问题**：审批必须在计费调用之前呈现，而参数校验只发生在调用内部，于是用户批准了一个几秒后就被拒的请求。重试只花一次模型往返，白批一次卡片花的却是人的注意力，而且下一张卡片会被更不信任地阅读。正确顺序是：`validate_only=true` 预检 → 通过才呈现审批 → 用户批准后不带该参数再调一次。
>
> **这段配方的读者是集成方，不是模型（2026-09-04 补，源于一次现网事故）。** 这个开关属于**调用方**：宿主若自己做预检，就会在提交点无条件赋值，模型写的 `validate_only` 一律作废。此前工具描述里也写着这段编排建议，而真正读描述的是**在选参数的模型**——一个以为审批循环归自己编排的模型于是照做了：它发 `validate_only=true`「先验一下」，并把这句话说给用户，然后拿回一次真实的、计费的、有产物的生成，还把它当成故障报给用户。而用户刚刚批准的那张卡片渲染的正是一次真实生成。
>
> 所以 schema 里那段描述现在只声明**所有权**（这个开关属于调用方 host；host 若接管则你写的值被忽略，调用可能真实执行并计费），编排配方留在这里。**给宿主的两条建议**：①若你自己接管这个开关，就在模型可见的工具描述或提示词里说明它不由模型决定；②接管要**留痕**——把「你写的 `validate_only` 未生效，本次是真实执行」写回那次调用的结果里，否则模型只能把成功的结果读成故障，并说出来。DeerFlow 侧的落地见其 `cfgpu-docs/preflight-middleware.md` §3.2.3 / R4。
>
> **`corrected_args`：正式提交前要改的参数。** 用**工具参数名**表达，调用方直接 `{**原参数, **corrected_args}` 覆盖即可，不需要自己掌握任何 per-model 知识（`payload` 承担不了这个用途：它说的是上游方言 `cfgpu_model_id` / `video_length` / `resolution_name`，得反向翻译）。
>
> **输出规格总是钉死（2026-11-02 起）。** `generate_image` / `generate_video` 的预检结果里，`corrected_args` **总是**含
> `aspect_ratio` 与 `resolution`，值就是正式调用实际会用的那一个——无论调用方传没传。缺省视频分辨率给出该模型的默认档；
> `adaptive` 原样下发的模型给 `adaptive`，上游没有自适应取值的模型给实际替换成的比例（如可灵 `16:9`）；不发比例的模型
> （万相 2.6 / 2.7 i2v、HappyHorse i2v / video-edit，画幅跟随输入素材）**一律给 `adaptive`**，即使调用方写了别的比例——
> 那个比例上游根本收不到。这两项只是把实际值写明，`{**原参数, **corrected_args}` 合并后发出的 payload 与预检完全相同，
> 所以审批卡可以直接显示画幅与分辨率两行。注意：卡片上若在预检后改了模型，带过去的是旧模型的档位，新模型不支持时会明确报错，
> 改模型后请重新预检。
>
> `model` 一键**只在模型选择被委托出去时**出现——即 `model="auto"` 或 `model=["a","b"]`（候选列表本质是"在这个子集里 auto"）。此时路由结果必须钉死：审批卡片上写 `auto` 等于没写，用户无从判断费用与时长；钉死也保证了正式提交跑的就是预检验过的那个模型。**显式指定的 model 一律不改写**，连规范化成 `model_name` 都不做——`adapter_id` / `cfgpu_model_id` / `display_name` 本就能解析到同一个 adapter，改写只会让卡片显示一个调用方没写过的名字。`model_used` 负责**报告**，`corrected_args` 负责**指令**，两个字段各司其职。
>
> 代价要知道：钉死 `model` 换掉了 `auto` 的 failover——预检与提交之间该模型若不可用，原本会自动路由到下一个候选，现在直接硬失败。这是有意的取舍：审批只有在它指名了真正会跑的东西时才有意义，而这种失败是显式且可重试的。
>
> 三条要点：①**失败与真实调用完全一致**——内部抛的是同一个 `CFGPUError`，`error_type` / `card_hint` / 各模型专有的错误回译都相同，所以预检通过即意味着参数被接受。**但异常不越过工具边界**：与本服务器所有工具一样，`tool_error_dict` 把它转成一个*正常返回*的错误字典，调用方拿到的是 `{"error": true, "error_type": ..., "message": ..., "retryable": false, "model_id": ...}` 而**不是**协议级异常，返回里也**不会有 `validated` 键**。判"预检没过"要看 `error is true`，别只看 `validated is false`——只认后者会把每一次被拒的调用当成通过放行；②它校验的是**请求合法**，不保证**生成成功**（远端 5xx、限流、内容审核仍可能发生），预检不是产物预览；③回显 `request_id` 但不回显 `caption` / `label`——与错误路径同理，预检没有产物可标注、可命名。`understand_vision` 恒同步、便宜、可重跑，且未知模型会回退 auto，故不设此参数。
>
> **`understand_vision` 上的它答的是另一个问题**（2026-08-28 加）：视觉理解是同步、便宜、可重跑的，前面没有审批卡片，所以本来不在预检清单里。但**宿主的预检是按 pattern 匹配的、不是按工具挑的**——只要这个工具进了那份清单，`validate_only` 就会作为一个普通入参发过来。而**未声明的入参不会被拒，会被静默丢掉**（FastMCP 的入参模型是普通 pydantic 模型，`extra="ignore"`；`model_dump_one_level` 只遍历已声明字段），于是那次"空跑"是一次真实的、计费的视觉理解调用，答案被丢弃后再跑一次。**从响应上看不出来**：被忽略的预检和成功的预检长得一模一样。所以判据不是"这个工具需不需要预检"，而是"它honor不honor这个开关"——后者从外面看得见，前者看不见。
>
> ⚠️ 与环境变量 `CFGPU_DRY_RUN` 无关且语义相反：后者是"打印请求日志但**照常发送**"的调试开关。

### 等待完成（`wait=True`）

```json
{
  "urls": ["https://cdn.cfgpu.com/..."],
  "expires_at": "2026-05-13T10:00:00Z",
  "payload": {"model": "seedream-v3", "prompt": "...", "size": "2K", "..." : "..."},
  "artifact": true,
  "status": "succeeded",
  "note": "Success. URLs already generated; no further task_status/task_wait polling needed."
}
```

加上 `return_metadata=True` / `--metadata`，返回全部字段：

```json
{
  "urls": ["https://cdn.cfgpu.com/..."],
  "expires_at": "2026-05-13T10:00:00Z",
  "task_id": "task-abc123",
  "model_used": "seedream-v3",
  "aspect_ratio": "16:9",
  "seed": 42,
  "usage": {"total_tokens": 100},
  "payload": {"model": "seedream-v3", "prompt": "...", "size": "2K", "..." : "..."}
}
```

### 不等待（`wait=False` / `--no-wait`）

```json
{
  "task_id": "task-abc123",
  "status": "pending",
  "elapsed_seconds": 0
}
```

传入 `request_id` 时，即时响应与之后的 `task_status` / `task_wait` 结果都会带上它，供跨 tool_call 关联——而 `task_id` 不再出现，因为那会是同一个串的第二个名字：

```json
{
  "status": "pending",
  "elapsed_seconds": 0,
  "request_id": "gen-用户自选-01"
}
```

> **单一句柄。** 每个返回（成功 / 未完成 / 错误）**只带一个 id**：传了 `request_id` 就是它，没传就是 `task_id`，两者都直接可用于 `task_status` / `task_wait`。这不是省字节——`task_id` 这个键曾在同一次生成里承载过两个不同的值（提交回执给行主键、收产物那一跳给上游 id），足以让调用方拿一个查不到任何东西的串去轮询。上游服务自己的任务 id 现在是纯内部字段，任何返回里都不出现。

### 异步任务查询（`task_status` / `task_wait`）

与 `generate_*` 保持一致：**任务成功后返回上方的扁平结果**（顶层 `urls` / `expires_at` / 元数据，外加 `artifact: true`），不再嵌套在 `result` 里。任务尚未完成时返回信封：

```json
{ "request_id": "gen-用户自选-01", "status": "running", "elapsed_seconds": 47 }
```

（没传 `request_id` 的调用，这里是 `"task_id": "task-abc123"`。）

`elapsed_seconds` 是**任务创建至今的整秒数**（下限 0），每个未终态信封都带。它是两次
`pending` 回复之间唯一会变的字段——没有它，第 1 次和第 40 次轮询的返回逐字节相同，
调用方（尤其是 LLM）只能凭空编一个「大概等了几分钟」。**要报等待时长就报这个数，不要
自己估**：各模型的排队与生成耗时相差一个数量级，本层不提供预估，也没有任何字段可以
被读成预估。

> `task_status` 对**非终态的异步任务**会做一次实时上游轮询再返回，所以反复调用它即可把 `wait=false` 提交的任务驱动到完成（客户端驱动轮询）；`task_wait` 则阻塞轮询直到终态或超时。

任务**失败**时，`task_status` 与 `task_wait` 都返回下方「错误」一节描述的标准 error dict（`error_type: "task_failed"`，并带 `model_id`），两者形状完全一致——不再有 `task_status` 独有的 `{status: "failed", error: "..."}` 信封。

### 怎么判断「这个请求结束了没有」

`generate_*` / `task_status` / `task_wait` 三类工具返回**同一套形状**。按这个顺序判，一次判完：

```
1. result["error"] is True        → 结束了（失败，或请求压根没成立）
2. result["artifact"] is True     → 结束了（成功，urls / inline_media 就在结果里）
3. 否则                            → 没结束，用句柄继续 task_status
                                     （result["request_id"]，没传过则 result["task_id"]）
```

**`status` 是机器枚举**，取值 `succeeded` / `running` / `pending` / `submitting` / `dispatching`（`failed` 走 error 通道，等不到）。给人和模型读的那句话在 `note` 里，不要拿它做控制流。`pending` 与 `running` 是**两个不同的事实**，不要合并：`pending` 表示上游报的是排队类状态（`queued` / `waiting` / `submitted` / `not_start`），任务还没开始跑；`running` 才是上游确认在执行。

后两个只在**恢复场景**下看得到——正常调用返回时早已越过它们。它们回答的是「这次提交到底发出去了没有」，这是决定能不能重发的唯一依据：

| `status` | 含义 | 你该怎么做 |
|---|---|---|
| `submitting` | 请求确定还没发给上游 | 没有计费，**用相同参数重发是安全的** |
| `dispatching` | 请求已发出、回应还在路上（另一个实例在处理，或调用方断开后本服务仍在等） | **可能已经计费。不要重发**，继续用同一个 id 查。回应一旦确定丢失，这个 id 会变成 `error_type: "submission_lost"`（可重试）的错误，不会一直停在这里 |

两者都是未终态，形状与 `pending` / `running` 完全一致（`{<句柄>, status, elapsed_seconds}`），所以按未终态处理的客户端不需要改代码——只有想要「该不该重发」这个答案时才需要读它们。

**`error: true` 一定意味着「这条线到此为止」**：任务还活着的情况绝不会走 error 通道。`generate_*(wait=true)` 等待超时、连续轮询失败放弃、轮询中撞上 token 失效——这三种任务都还在上游跑，返回的都是未终态信封而不是错误。服务端自己的临时故障也一样：读不出任务记录（数据库连不上等）或轮询时出现无法分类的异常，返回 `status: "running"` + `last_error{error_type: "unknown", retryable: true}`，稍后再查即可：

```json
{
  "request_id": "gen-用户自选-01",
  "status": "running",
  "last_error": {
    "error_type": "auth",
    "message": "API Token 无效或已过期，请检查 CFGPU_API_TOKEN。",
    "retryable": false,
    "consecutive_failures": 5,
    "elapsed": 187
  }
}
```

**`last_error` 回答的是「为什么这次没等到结果」，不是「任务怎么了」。** 它出现与否本身就是信号：

- **没有它** = 服务端一路正常观察到最后，任务确实在跑，只是还没做完。继续 `task_status` 即可。
- **有它** = 服务端有一段时间没看见这个任务了，`status: "running"` 只代表**未观测到终态**。先看 `last_error.error_type`：`auth` 要先修凭据再轮询（不修的话继续轮也是白轮，`retryable` 会是 `false`）；`timeout` / `unknown` 直接再调 `task_status`。

`task_status` 也会带 `last_error`（此前只有 `task_wait` 会）：它每次调用会做一次实时重查，那次重查如果撞上**不会自愈**的错误（模型下架、上游持续拒绝的凭据），就带着 `last_error` 返回未终态信封，而不是给你一个干净的 `status: "running"` —— 后者会把你推进一个不会终止的轮询循环。可重试的抖动仍然静默回落到上一次已知状态，形状不变。这种单次重查没有 `elapsed` / `consecutive_failures`（那是「等」的属性），所以那两个键不出现。

这里的 `retryable` 只回答**「再调一次 `task_status` 有没有希望」**，与顶层 error dict 里那个「重发整个请求安不安全」是两回事。

**反过来，上游明确判死的任务不会出现在 `last_error` 里。** 有一类失败是上游用 HTTP 200 回的 —— 状态行说「这次查询成功」，body 里的 `error` 说「任务完了」，例如：

```
The request failed because the output video may be related to copyright restrictions.
```

这种响应现在收敛成标准的终态错误（`error: true`、`error_type: "task_failed"`、`retryable: false`，带句柄——传了 `request_id` 就是它，否则是 `task_id`），`generate_*(wait=true)` / `task_status` / `task_wait` 三处一致。此前它被当成一次「轮询失败」，于是拿到的是 `status: "running"` + `last_error{error_type: "unknown", retryable: true}` —— 一条永远不会再变的任务，却被告知继续轮询。**所以：看到 `last_error` 就按上面那条走（再查一次 / 先修凭据），不必怀疑任务其实已经死了。**

> 两个不在这套契约里的例外：`validate_only` 预检返回 `{validated, model_used, …}`，三个键一个都没有，判据是 `"validated" in result`；`understand_vision` 返回文本，没有 `artifact` / `task_id`，恒同步，终态判据只有「没有 `error`」。

### 错误

**Mode A（MCP）和 Mode B（Agent SDK）**：工具层捕获所有错误，返回结构化 dict，确保 LLM 能读取错误原因：

```json
{
  "error": true,
  "error_type": "invalid_params",
  "message": "请求参数错误：image size must be at least 3686400 pixels 请根据校验原因调整通用参数，或重新选择支持该任务的模型。",
  "retryable": false,
  "model_id": "gpt-image-2"
}
```

当 `error_type` 为 `invalid_params`、`model_unavailable` 或 `content_blocked` 时，`message` 会追加一句通用提示（调整参数或换模型），`model_id` 字段也会出现在 dict 中。

**错误文本不会点名任何查询类工具**（`get_model_card` / `list_models` / `list_model_profiles` / `list_voice_profiles`）。哪些工具对外暴露由宿主的 `disabled_tools` 决定，Mode B / CLI 的工具名也不同，所以点名一个工具，可能指向一个不存在的工具。错误文本只写数据：task ID（如「tasks 含 reference_to_video 的模型」）、字段名（如音色目录的 `voice` 字段）、`task_type`。LLM 再用手头有的工具去查这些数据。宿主若改了工具名，不必改写错误文本。（`model_id` 即全局唯一的 `model_name`；对外从不暴露 MCP 内部的 `adapter_id` / `cfgpu_model_id`。）

`error_type` 可取值：`auth` | `rate_limit` | `quota_exceeded` | `content_blocked` | `invalid_params` | `model_unavailable` | `task_failed` | `timeout` | `unknown`

> **任务还活着时不会走这个通道。** 等待超时、连续轮询失败放弃、轮询中 token 失效——这三种都返回上一节的未终态信封（带句柄，可能带 `last_error`），不是错误。所以拿到 error dict 就可以认定这条线已经结束，不必再去反推。
>
> 单次轮询请求打不通不会立刻判失败：可重试的错误会被吸收，连续 5 次才放弃。真正的上限是该模型的轮询超时（`poll_config.default_timeout`，H3 是 1500s），与单次 HTTP 超时（`http_timeout`）是两回事。
>
> **`timeout` 分两种，顶层 `phase` 说明是哪一种，别改错配置项。** `phase: "request"` 是连上了但上游没在 `http_timeout` 内答完；`phase: "connect"` 是 DNS / TCP / TLS 没在 `connect_timeout` 内完成，**上游根本没收到请求** —— 这几乎总是部署机器到该上游的网络不通（内网环境、出口策略、DNS），把 `http_timeout` 调大不会有任何作用。两种都带 `original.elapsed`（实测耗时，不是配置值），拿它和两个配置值一比即可确认。
>
> **该调哪个配置项不写在 `message` 里。** `message` 的读者是 agent，它改不了服务端的 config.yaml，写进去只会挤掉它真能做的那一步（重试）。配置项的完整路径（按 provider 区分，如 `cfgpu_api.http_timeout` / `providers.<name>.connect_timeout`）在服务端日志的 WARNING 里，Mode B 直接调 service 层的集成方也可从 `CFGPUError.original["setting"]` 读到。
>
> **`outcome_unknown: true` 曾是唯一一种「不知道成没成」的结果。它现在基本不会再出现在提交路径上**：任务行先于 POST 落库，所以「既没拿到 task_id 也没落库」不再成立。提交请求（POST）的 `phase: "request"` 超时、传输层错误、上游 5xx 现在统一得到 `error_type: "submission_lost"`、`retryable: true`（`phase` 仍在顶层）。含义是：**这次请求的结果无法取回，直接重发**。这一次 POST 的回应是结果（同步模型）或上游 task_id（异步模型）唯一的载体，回应丢了就没有第二条路，所以**不要用 `task_status` 去等它**——它查到的是同一个 `submission_lost`，不会再变。`understand_vision` 的文案额外提示：耗时过长导致的，可降低 `analysis_depth`、缩短视频或收窄问题后再调用。
>
> 相对地，`phase: "connect"` 的超时上游根本没收到，`retryable` 为 `true`，安全重发。
>
> 这类失败要少发生，根本办法是让 `http_timeout` 覆盖模型的真实耗时（`cfgpu_api.http_timeout` 或 `providers.<name>.http_timeout`）。

**Mode B service 层直接调用**：service 函数抛出 `CFGPUError`，需自行捕获：

```python
from cfgpu_mcp.errors import CFGPUError

try:
    result = await image_svc.generate_image(...)
except CFGPUError as e:
    print(e.error_type)    # "auth" | "invalid_params" | ...
    print(e.user_message)  # 人类可读的错误描述
    print(e.retryable)     # True 表示重发这个请求是安全的
    print(e.outcome_unknown)  # True 表示上游可能已受理并计费，无法确认，勿盲目重发
    print(e.original)      # 原始 HTTP 响应体
```

**Mode C（CLI）**：错误输出到 stderr，exit code 为 1：

```
Error [auth]: CFGPU_API_TOKEN 未设置，请在环境变量中配置 API Token。
```
