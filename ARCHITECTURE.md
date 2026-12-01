# CFGPU MCP Server — 架构文档

面向新开发者的设计理念与维护指南。

---

## 目录

1. [设计目标](#1-设计目标)
2. [三种部署模式](#2-三种部署模式)
3. [核心概念](#3-核心概念)
4. [分层架构](#4-分层架构)
5. [模型系统](#5-模型系统)
6. [任务生命周期](#6-任务生命周期)
7. [错误处理](#7-错误处理)
8. [文件结构速查](#8-文件结构速查)
9. [常见开发任务](#9-常见开发任务)

---

## 1. 设计目标

**单一 service 层，多种访问形态。**

同一套生成逻辑（路由 → 构建 payload → 轮询 → 返回结果）需要被三类调用方使用：MCP Host（Claude Desktop）、自建 Agent（Anthropic / OpenAI / LangGraph SDK）、命令行脚本。如果为每种调用方各写一套业务逻辑，三份代码会立即产生行为不一致。

解决方案：所有业务逻辑下沉到 `service/`，各访问层只做协议适配，不含逻辑：

```
访问层（MCP tools / agent / CLI）
        │ 参数透传，无逻辑
    service/          ← 唯一的业务逻辑所在
        │
    task_manager.py   ← 同步/异步任务调度
        │
    adapters/         ← 模型差异封装
        │
    cfgpu_client.py   ← HTTP，唯一知道 API URL 的地方
```

**推论**：新增功能时，先判断它属于哪一层，只在对应层实现，不要把 HTTP 知识带入 service 层，也不要把业务逻辑带入 tools 层。

---

## 2. 三种部署模式

| 模式 | 入口 | 适用场景 |
|------|------|---------|
| **Mode A** MCP stdio | `server.py` → `tools/` | Claude Desktop、任何 MCP Host |
| **Mode B** Agent Direct | `agent/dispatcher.py` / `agent/*_tools.py` | 自建 Agent，LLM 驱动工具调用 |
| **Mode C** CLI | `cli/main.py` → `cli/cmd_*.py` | 命令行脚本、Shell 管道 |

三种模式调用的是完全相同的 `service/` 函数，返回完全相同的 dict 结构。

### Mode A — MCP 协议适配层的存在意义

`tools/generate.py`（及 `tools/tasks.py`、`tools/models.py`）的存在是 FastMCP 的限制：FastMCP 通过函数签名来生成 JSON Schema，不支持直接传入 Pydantic 模型。因此 `tools/` 层必须把所有参数显式重声明一遍，然后原样转发给 `service/`。**这一层不含任何逻辑，修改时只需同步参数列表。**

**参数描述不重复声明**：FastMCP 从裸函数签名生成的 schema 不带任何 per-parameter 描述（只有 docstring 作为工具级描述）。为避免在 wrapper 里重抄一份 `Field(description=...)`，`server.py` 在注册完所有工具后调用 `_inject_param_descriptions(mcp)`，从 `tool_registry.get_field_descriptions(tool_name)`（描述的单一来源）回填到每个 FastMCP 工具的 `parameters.properties[*].description`。因此 MCP client 看到的 per-param 描述与 Mode B / OpenAI / LangGraph 完全一致，且只维护 `tool_registry.py` 一处。`test_schema_consistency.py` 中的 `test_mcp_schema_carries_pydantic_descriptions` 守住这一致性。

**MCP 工具名与 Mode B 的一致性**：`server.py` 将 FastMCP server 命名为 `cfgpu`（`FastMCP("cfgpu")`）。某些 MCP 客户端（如 `langchain-mcp-adapters`）加载工具时会自动拼接 `{server_name}_{tool_name}`，即 `cfgpu_generate_image`、`cfgpu_generate_video` 等。Mode B 的 `get_langgraph_tools()` 返回的 `StructuredTool` 名称为原始的 `generate_image`，不含前缀。如需通过 MCP 协议接入 LangGraph，需注意这一命名差异。

**Mode A 的两种传输：stdio 与 streamable-http**。`server.main()` 按 `settings.transport`（config.yaml）分发：

- `stdio`（默认）：单进程单用户，桌面端 MCP Host。token 取 `CFGPU_API_TOKEN` 环境变量。
- `streamable-http`：多租户、可水平扩展。`http_app.py` 自建 uvicorn + 一层纯 ASGI `RequestContextMiddleware`，把每个请求的 `Authorization: Bearer <token>` 绑定到请求级 ContextVar（`context.py`），底层 `CFGPUClient` 逐请求注入该 token——共享连接池服务所有租户，不再全局共用一个 token。uvicorn 不在核心依赖里，需装 `http` extra：`pip install -e ".[http]"`。配 `stateless_http=True` 时每请求独立,可放在 LB 后跑 N 个实例。**`http.stateless` 必须为 `true`**：`false` 时 FastMCP 在长生命周期的 session task 内执行工具调用，请求级 ContextVar 会被冻结在该 session 的首个请求上，导致后续请求复用首个调用者的 token（跨租户泄漏）；`build_http_app()` 因此在 `stateless=false` 时直接拒绝启动。

两种传输共用同一套 `service/`，唯一的有状态点是 task 存储（见 §6，可配置 SQLite / Postgres）。详见 `docs/streamable/http-mcp-servers.md`。

### Mode B — 工具 schema 的单一来源

`tool_registry.py` 是 Mode B 的核心：它定义了所有工具的 Pydantic 输入模型，并提供：

- `get_anthropic_tools()` → Anthropic SDK 格式
- `get_openai_tools()` → OpenAI SDK 格式（`agent/openai_tools.py`）
- `get_langgraph_tools()` → LangChain `StructuredTool` 列表（`agent/langgraph_tools.py`）

三个函数共享同一批 Pydantic 模型（`_REGISTRY`），schema 只需维护一处。

### Mode C — stdout/stderr 分离

CLI 的核心设计原则：**stdout = 纯 URL（可 pipe），stderr = 进度 + 元数据 + 错误**。这让 `cfgpu generate image "..." | xargs open` 之类的 Shell 组合可以正常工作。每个 `cmd_*.py` 文件用自己的 `_run()` 函数包裹 `asyncio.run()`，并在 `finally` 中调用 `config.close()` 清理 HTTP 连接和 DB。

---

## 3. 核心概念

### 3.1 四种模型标识符

每个模型有四个 ID，**绝对不能混用**：

| 名称 | 示例 | 用途 |
|------|------|------|
| `adapter_id` | `wan-2-0-fast` | 目录名、registry key、内部日志；**不对外暴露** |
| `display_name` | `WAN 2.0 Fast (...)` | `list_models()` 返回值中展示 |
| `cfgpu_model_id` | `wan-video-fast` | **只在** `build_payload()` 里写入 API 请求体；**不对外暴露** |
| `model_name` | `wan-video-fast` | 唯一对外公开的模型标识——`model=` 参数、`list_models()` 的 `model_id`、`model_used`、错误里的 `model_id` 一律用它 |

此外每个模型还有一个 `provider`（**不是标识符**，是"谁来提供这个模型"）。缺省是 `cfgpu`，也就是本文其余部分默认的那个上游。详见 §3.4。

`list_models()` 返回 `model_id`（即 `model_name`）+ `display_name`，**不回传 `adapter_id` 或 `cfgpu_model_id`**。新开发者最常见的错误：在 `build_payload()` 以外的地方使用 `cfgpu_model_id`，或者把 `adapter_id` 传给调用方/写进对外可见的结果。`registry.get()` 依次按 `model_name` → `adapter_id` → `cfgpu_model_id` → `display_name` 解析，因此旧调用方传 `adapter_id`/`cfgpu_model_id` 仍能命中，但工具 schema 的 `model` 枚举、`list_models`、`model_used`、错误 `model_id` 只会**出现** `model_name` 的取值。

#### Agent-facing media task profiles

`capabilities/media_tasks.yaml` is the single vocabulary of stable, user-facing
media tasks — the **only** vocabulary for what a model can do (2026-10-09; see the
next section for the adapter-internal `capabilities` list it replaced). Each
`models/<adapter_id>/adapter.yaml` lists its IDs under `tasks:` (inherited through
`extends`, validated by `task_catalog.parse_tasks` at load: known ID, matching
`task_type`). The list holds task IDs only — no
payload field names, no parameter ranges. In particular, `reference_to_video` and
`video_edit` are distinct tasks even when a provider transports both through a
reference-video field.

`list_model_profiles(media_type?, required_tasks?, match=all)` returns this catalog and is the only model-selection
tool an agent should receive. Task lists are selection metadata *and* the code's
gates; `adapter.yaml`, `tool_param_constraints.json`, and adapter validation remain
the authoritative control-plane definitions of actual parameters and legal values.

#### 视频输入契约 `inputs:` 与任务的 `requires`（2026-10-09）

**问题。** 同一个事实「这个模型收什么素材」原来有三份互不相干的副本：各 adapter `supports()`
里的手写检查、只有部分模型声明的 `max_reference_*` / `allow_audio_only_reference`、以及手写的
`profile.yaml`。三者各自漂移：`reference_to_video` 的描述写着「images, videos, or audio」，可
Kling / Grok / HappyHorse / 万相 2.6 r2v 都标了它却一个音频都不收；`wan2.6-t2v` 能收驱动音频，
profile 里却没有 `audio_driven_video`；适配器层的 `audio_generate` 在 Seedance 上是「输出带声音」，
在万相上是「可以传驱动音频」。agent 用 `required_tasks` 找「能用音频的模型」，返回的一半根本不收音频。

**音频按用途分，而不是按槽位分。** 同一个 `reference_audios` 槽有三种互不相同的契约，区别在于对
**输出**承诺了什么：`driving`（原样作为成片音轨，画面跟随，只有它保证原声可闻、口型对齐）、`voice`
（绑定到某个视觉参考的音色样本，模型用该音色说新台词，`wan2.7-r2v` 的 `reference_voice`）、`reference`
（由 prompt 指挥的素材，Seedance 卡片示例是背景音乐，MiniMax-H3 官方示例是音色参考，不保证原声保留）。
「根据这段语音生成视频」只该路由到 `driving`：用 `reference` 模型也会成功、也会计费，结果却是一条
口型对不上的视频 —— 正是本项目反复避免的「看起来合理、照样计费、却不是要的那条」。所以 role 是
必填枚举而不是布尔值，`parse_inputs` 拒绝缺省。

**单一来源。** 每个视频模型在 `adapter.yaml` 声明 `inputs:`（`adapters/inputs.py`）：槽 → `{max?}`，
音频槽另带 `role` 与 `standalone`（能否不带任何图/视频单独传）。缺席的槽 = 不接受；`inputs: {}` = 不收任何素材；
变体用 `slot: null` 去掉从 `extends` 继承来的槽（`_merge_extends` 对 dict 字段是一层合并，正好逐槽覆盖）。
旧键 `max_reference_*` / `allow_audio_only_reference` 在 `from_config` 直接报错而不是被忽略 —— 一个被静默丢掉
的上限就是一个不再执行、也没人知道的上限。三个读者：

- **`ModelAdapter.supports()`** 执行数量上限与 `standalone` 规则（`check_declared_inputs`），替代了 Seedance 的
  上限循环、MiniMax-H3 的 `_REFERENCE_LIMITS` 和 cfdream r2v 的 `MAX_REFERENCE_*`。顺带补上了 `wan-video` /
  `wan-video-fast` 此前完全没有的 9/3/3 上限。
- **`list_model_profiles`** 给每个视频模型加 `inputs` 字段（新增字段，向后兼容）。这是逐模型的列表，所以能写
  逐模型的上限，不违背 `x-cfgpu-media`「schema 只写宽松事实」的原则。

**role 的含义随目录发布：`input_roles`（2026-10-21）。** 每行只写 role 的取值，含义原来只在 `inputs.py` 的
注释里，agent 看不到。一次线上对话里，agent 要「把视频里的人换成参考图角色」，只看到 Seedance 的
`reference_videos.role: reference`，把它读成「只能参考、不能编辑」，于是给出的路线只有 `source` 编辑模型和
「重做关键帧再图生视频」（后者保不住机位与时长），漏掉了最贴合的「参考视频 + 编辑类 prompt」。现在含义写在
`inputs.ROLE_DESCRIPTIONS` 一处（`AUDIO_ROLES` / `VIDEO_ROLES` 由它的键派生），`list_model_profiles` 在
`task_catalog` 旁返回 `input_roles`，只含本次结果用到的 role。选了全局一份而不是逐行写说明：词表封闭、各模型相同，
逐行重复十几遍只会被略读；也不加 `can_be_edit_source` 之类的派生布尔值 —— 它由 `tasks` × `role` 推得出，是
第三份副本，而且说不出「要靠 prompt 点名」这一步。测试：`test_input_roles_define_exactly_the_roles_the_rows_carry`、
`test_role_descriptions_cover_every_declarable_role`。

role 说明解决不了硬性参数：Seedance 2.5 的编辑要求 `aspect_ratio=adaptive` + `duration_seconds=-1`，否则就成了
参考生视频或被上游拒绝。所以 `task_parameters.yaml` 同时给 Seedance 系 6 个模型加了 `video_edit` 模板（2.0 系
共用一个 YAML 锚点，只固定 `adaptive`；2.0 卡片的编辑示例用的是具体时长，没有 2.5 那样的约束）。
`test_edit_template_passes_the_preflight_unchanged` 把模板加上必需素材送进 `validate_request`，
要求模板值不被 `corrected_args` 改写、2.5 推导出 `omni_reference_task_type: auto`；
`test_task_parameter_templates_name_only_models_that_claim_the_task` 要求模板只挂在声明了该任务的 `model_name` 上。
Kling 两款随后（2026-10-22）以 `model_specific: {refer_type: base}` 加入，不必在模板里放源视频 URL 的占位符；MiniMax-H3 暂未加模板。

**图片与理解模型也声明 `inputs`（2026-10-09）。** 槽集合按工具区分（`INPUT_SLOTS`）：图片 `reference_images` / `regions`，
理解 `images` / `video` / `regions`；`regions` 的上限是 `max_per_image`。参考图上限以前写死在代码里
（`seedream.py` 的 `max_refs` —— Pro 10、其余 14；`wan_image.py` 的 `_MAX_IMAGES = 9`），区域上限是单独的
`max_regions_per_image` 键，agent 都看不见；现在都在 `inputs`，旧键加载即报错。这两类模型由基类 `supports()` 拒绝
未声明的槽（视频仍由 adapter 自己拒，好让拒绝理由点名兄弟模型）；区域上限仍由 `regions.check_regions` 执行，因为它的
拒绝理由要告诉调用方怎么拆分。`test_image_tasks.py` 要求参考图上限与 `supports()` 一致、`regions` 槽 ⟺ 区域任务
（图片 `region_edit` / 理解 `region_understanding`）。纯内部迁移：上限值不变，450 个请求的路由矩阵无变化。

**两个目录共用一个行构造（2026-10-09）。** `list_models` 与 `list_model_profiles` 以前各自拼每个模型的字典，`inputs` /
`outputs` / `aspect_ratios` 每加一个字段都要改两处，漏一处两个视图就对同一个模型说法不一。现在都调用
`service/model._profile_row`；`list_models` 只多一个 `is_async`，定位为运维/调试视图（生产 `config.yaml` 禁用它），
agent 选模型用 `list_model_profiles`（任务过滤 + 参数模板）。`test_list_models_rows_are_the_profile_rows_plus_is_async`
钉住两者逐行相等。
- **测试**（`tests/unit/test_video_inputs.py`）对每个视频模型枚举素材槽 × 数量（0、1、max、max+1）组合，
  调 `supports()`，双向核对：被接受的请求不得用到未声明的槽、不得超过上限、未声明 `standalone` 不得纯音频；
  每个声明的槽和上限都必须有被接受的请求真正用到。

**未声明的槽仍由各 adapter 自己拒绝**，而不是由基类统一拒绝。原因是拒绝理由：HappyHorse 的「首帧和参考图冲突」
要指名 `happyhorse-1.0-i2v` / `-r2v`，`frames_vs_references_reason` 要给出两条改法 —— 基类先拦下来只能说
「不接受 first_frame」，补救信息就丢了。代价是声明与代码各有一份，由上面的探测测试锁成一份。组合规则
（首帧与参考互斥、驱动音频只配首帧、每个视觉参考最多一段音色）同理留在 adapter 里。

**任务声明自己需要什么输入。** `media_tasks.yaml` 的视频任务可带 `requires: {all?, any?, audio_role?}`，原样随
`task_catalog` 发布给 agent。`reference_to_video` 收窄为 `any: [reference_images, reference_videos]`，描述里不再
承诺音频；`audio_driven_video` 为 `all: [reference_audios], audio_role: driving`。测试要求 profile 声明的每个任务都被
`inputs` 结构上覆盖，且 `supports()` 至少接受一个携带这些输入的请求；`audio_driven_video` 与 `role: driving` 双向蕴含，
因为它是唯一完全由输入事实决定的任务。`voice_reference_video`（2026-10-14，用样本的音色说 prompt 里的新台词）的
`audio_role` 是列表 `[voice, reference]`，只**单向**检查：声明它 ⟹ 槽 role 在列表内且声明了 `synced_audio_output`。
反方向不成立——`reference` 槽可能只用来带背景音乐或节奏——所以逐模型确认后 opt-in：`wan2.7-r2v`（`role: voice`）、Seedance 2.0 家族（2.0 / fast / mini / 2.5）与 MiniMax-H3 / `cfdream/minimax-h3-r2v`（参考音频支持音色克隆与锁定，2026-10-15）。**测试证明不了语义能力**：MiniMax-H3 收参考视频，所以 `video_edit` 能过结构检查，
但它是否真的编辑得好仍只有卡片和实测能回答。

**场景任务与 `supports()` 双向一致（2026-10-09）。** 有七个任务只描述素材的形状，因此是否具备完全由 `supports()`
决定：视频的 `text_to_video`（无素材）、`image_to_video`（只有首帧）、`first_last_frame`（首尾帧）、`reference_to_video`
（参考图和/或 `role: reference` 的参考视频，无帧、无音频；带 `source` 视频的请求一律算编辑）；图片的 `text_to_image` /
`image_to_image` / `multi_image_fusion`（0 / 1 / 2 张参考图）。上面的检查只有一个方向（声明的必须可达），漏掉的正是
最隐蔽的一种漂移：模型做得了却没声明，按任务筛选的 agent 就看不见它，而且没有任何请求会失败把它暴露出来。
`test_video_inputs.py::test_scenario_tasks_are_claimed_exactly_when_supports_accepts_them` 与
`test_image_tasks.py` 用探针请求逐一比对，要求「声明 ⟺ 接受」；`role: source` 的视频槽必须配 `video_edit` 或
`video_extend`。上线时视频侧零差异；图片侧查出 CF Image 2 与四个 Nano Banana 一直把整组参考图原样下发却没声明
`multi_image_fusion`，已补上。`auto` 路由在 144 个图片请求矩阵上无变化（这些请求本来就选 CF Image 2）。

**`outputs.audio`：输出有没有声音（2026-10-09）。** 视频 adapter.yaml 新增 `outputs: {audio: always | switchable | never}`
（`adapters/inputs.py` 的 `AUDIO_OUTPUTS`；缺省 = 文档未说明，例如声音跟随源视频的编辑模型）。这个事实以前写了两遍：
`synced_audio_output` 任务（给 agent）和各 adapter 是否下发 `with_audio`（代码），前者漂移了——可灵、cfdream H3 两个都
受开关控制，Grok 与万相 2.6/2.7 恒出声（万相不给驱动音频时自动配音），却都没声明。现在测试要求双向一致：
`synced_audio_output` ⟺ `always`/`switchable`；`switchable` ⟺ `with_audio` 改变 payload（对每个 adapter 实际构造
两份 payload 比较）。声明：`wan-2-0`（Seedance 全族继承）、可灵、cfdream H3 为 `switchable`；`MiniMax-H3`、Grok、万相
2.6/2.7 的 t2v/i2v/r2v 为 `always`；`wan2.7-videoedit` 与 HappyHorse 不声明（编辑模型的声音跟随源视频，HappyHorse
文生/图生/参考的文档未说明）。`list_models` / `list_model_profiles` 以 `outputs` 发布。路由不读这个任务，`auto` 不变。
钉住 `with_audio` 仍只在可灵上做（见下文），`switchable` 只说明开关有效，不改变这一范围。

任务 id 没有改名，`catalog_version` 不变。按音频用途拆出新任务仍是后续一步。

**`catalog_version: 3`：`transparent_background` 改名为 `transparent_source_edit`（2026-11-27）。** 旧 id 描述的是结果
属性（透明背景）而不是操作（编辑一张已带透明通道的原图），而「透明背景」正是用户要一张新的透明底图时的说法——agent 选
`required_tasks` 时只看得到 id，于是先筛到它、落在 Seedream 上。新生成透明底图是 `transparent_output`。没有把旧名让给
`transparent_output`：同名改义时缓存的筛选条件不会报错，只会静默换一批模型，这正是 `catalog_version` 要防的；改名让旧 id
按未知值报错。Seedream 与 CF Image 2 的透明背景拒绝理由都指向 `transparent_output` 任务而不写模型名，模型增减或下架都不会让它过时。卡片词表测试把旧 id 列入退役词。

**`catalog_version: 2`：删除没有调用开关的任务（2026-10-09）。** `web_grounded_generation`（Seedance 全族、Seedream
4.0/4.5/5.0 lite）与 `tool_calling` / `visual_agent`（qwen 全族）从词表删除。三者都没有任何工具参数能触发 —— agent
按它们筛出模型，却无法在调用里要求这件事；qwen 四个模型声明完全相同，也没有区分度。agent 选模型看的是这次调用能做
什么，而不是模型背后还有什么本事。`web_grounded_generation` 是唯一的 `cross_media` 任务，这个媒体类型随之删除。
`catalog_version` 现在由 `media_tasks.yaml` 顶层的 `catalog_version` 单独给出（以前直接取 `schema_version`）：删除或改义
任务 id 就加一，缓存了旧筛选条件的 agent 会得到参数错误，而不是静默的空结果。上游联网搜索本身没有被禁：经
`model_specific` 传的 `tools` 照旧原样下发，卡片里的上游参数说明也保留。路由与代码门槛都不读这三个任务，`auto` 不变。
卡片词表测试把三个 id 加入退役词，防止回流。

同一版本 2 里还删了 `image_reasoning` / `long_context` / `long_video_understanding` / `long_document_understanding`：它们描述的是
模型素质而不是请求，没有任何参数能要求它们，四个 qwen 模型的声明也完全相同（`understand_vision` 甚至不收文档）。分支尚未发布，
所以两批删除并在一个版本里，对外只有一次不兼容变更。理解类词表剩 `image_understanding` / `video_understanding` /
`region_understanding`，都只由请求携带的素材决定，`test_image_tasks.py` 用探针要求它们与 `supports()` 双向一致。
qwen 四个模型之间的区别本来就由 `analysis_depth_default_for`（fast / balanced / thorough）与成本、速度档位表达。

#### 废弃适配器内部的 `capabilities` 词表；`tasks:` 并入 adapter.yaml；视频也分用途（2026-10-09）

**问题。** 每个模型原来有两份「能做什么」：`adapter.yaml` 的 `capabilities`（30 个词，给代码用）和 `profile.yaml`
的 canonical task（给 agent 用）。逐词核查后，只有 7 个词真被代码读：视频场景检查（Seedance / Kling 把请求映射成
`text_to_video` / `image_to_video` / `first_last_frame` / `multi_modal_reference` 再查表）、区域门控、组图门控、两个
Seedream 功能开关、router 加分；其余 23 个（`video_edit`、`video_extend`、`audio_generate`、`web_search`、`sample_mode`、qwen
那一组……）没有任何代码读，只是一份会漂移的副本。`audio_generate` 一词两义正是这样来的。

**做法。**

- **`tasks:` 并入 adapter.yaml，`profile.yaml` 删除。** 每个模型一个文件；变体经 `extends` 继承 task，原来 19 个与父级一字不差
  的手抄 profile 随之消失。`from_config` 遇到 `capabilities` 键直接报错（与 `max_reference_*` 同理：被静默丢掉的声明就是不再
  生效、也没人知道的声明）。
- **代码门控改读 `tasks` 或 `inputs`。** 区域（`region_edit` / `region_understanding`）、组图（`multi_image_group`）、
  `layer_decomposition`、`transparent_background` 读 `adapter.tasks`；Seedance / Kling 的「推断场景 → 查能力」换成
  「请求用到的槽是否在 `inputs:` 里」，拒绝理由从 `does not support multi_modal_reference (capabilities: …)` 变为
  `<model_name> does not accept reference_images`。`models_with_capability` → `models_with_task`。
- **`reference_videos` 也有 `role`**：`reference`（由 prompt 指挥的素材；会编辑/延长的模型上，prompt 也可以让它成为被编辑的
  对象）或 `source`（永远是被编辑/续写的那段：万相 2.7 i2v 的 `first_clip`、万相 / HappyHorse 编辑模型的源视频）。与音频一样是
  必填枚举。Kling 的 `refer_type=base` 只能经 `model_specific`（`refer_type` 简写或整体覆盖 `video_list`）触达，所以声明为 `reference`。
- **「能出几张图」不是任务。** gpt-image-2 的 `multi_image_group` 能力是 10/08 为「按 `n` 出多张」加的，但它出的是互相独立的
  图，不是 canonical 任务描述的「连贯组图」，profile 也没声明它。现在由 `max_images_per_request` 表达「按 `n` 出图，上限 N」，
  `None` 表示忽略 `n`。由此发现并修掉一个已有 bug：nano-banana 全系经 `extends` 继承了 gpt-image-2 的组图能力和上限 10，
  `NanoBananaAdapter` 却从不发 `n` —— router 为 `n>1` 偏好它，结果静默只出一张。`nano-banana-2` 现在显式 `max_images_per_request: ~`。
- **router 加分逐条重判**（见 §路由打分）：区域 +3 删除（`supports()` 已排除所有不具备 `region_edit` 的模型，幸存者都有，加分不排序
  任何东西）；视频参考视频的 +3 改为「`reference_videos.role == reference`」—— 这条不是摆设：单传一个参考视频时万相 2.7 i2v 会
  当作续写源接受，是这条加分让参考生视频模型排在前面。在 120 组 `quality_tier × 素材组合 × 分辨率 / 中英文 prompt` 的
  `model="auto"` 请求上对比改动前后，选中模型 0 处变化。
- **card 的「能力标签」行改为 `任务（tasks）` 行**，测试要求它与 `tasks:` 逐项相等，并禁止退役词出现在 card 里（`tools.type:
  web_search` 这类上游字段除外）。`list_models` 的 `capabilities` 字段换成 `tasks`（视频模型另带 `inputs`）。
- **拒绝理由只用 `model_name`**：adapter 里 85 处 `f"{self.adapter_id} …"` 改为 `model_name`，`test_video_inputs.py` 枚举所有
  `adapter_id != model_name` 的视频模型的拒绝理由，断言既不含 `adapter_id` 也不含 `capabilit`。

**四种 `task_type`**：`image` / `video` / `audio` 三类都是**媒体生成**（返回 `urls`），而 `understand`（视觉理解 / 图像推理 / 视频理解，如 Qwen3-VL）是**返回文本**的对话类任务——走 OpenAI 兼容的 `/model/v1/chat/completions`，结果落在 `NormalizedResult.message`（assistant 消息 `{role, content[, reasoning_content]}`，回答是 `content`、Thinking 模型的推理过程是 `reasoning_content`）与 `response_id`，`urls` 为空。其工具返回 chat-completion 结构 `{id, model, message, payload, references[, usage]}`（`references` 为被分析素材的统一清单 `[{slot, index, role, url, ref?}]`，MCP 下进 `structuredContent`）（`usage` 受 `return_metadata` 控制）。路由、`supports()`、`select_model()` 都按 `task_type` 隔离，understand 请求永远不会选中媒体模型，反之亦然。

### 3.2 同步模型 vs 异步模型

通过 `adapter.yaml` 中的 `is_async` 字段区分：

| | 同步（`is_async: false`） | 异步（`is_async: true`） |
|-|--------------------------|--------------------------|
| 代表模型 | Seedream（图片）、MiniMax 语音、Qwen3-VL（视觉理解） | WAN 2.0（视频）、GPT Image 2、Nano Banana（图片）、豆包 seed-tts |
| POST 响应 | 直接包含图片 URL | 包含 `task_id`，需轮询 |
| `TaskManager.create()` | 立即写 `succeeded` 到 DB | 写 `pending`，等待轮询 |
| `TaskManager.wait()` | 立即返回（no-op） | 指数退避轮询直到完成 |
| 典型耗时 | 2–5 秒 | 30–600 秒 |

两类模型对调用方（service 层）完全透明，`TaskManager` 内部已处理差异。

### 3.3 `model` 参数与路由逻辑

`model` 接受三种形态，由 `ModelRouter.resolve(req)` 统一分发：

| 取值 | 例子 | 行为 |
|---|---|---|
| 单个 id（str） | `"wan-2-0"` | `get_adapter()` 精确取该模型，跳过打分；仍调一次 `supports(req)` 校验 |
| id 列表（list[str]） | `["wan-2-0", "wan-2-0-fast"]` | `select_model(allowed=...)` 仅在该候选范围内打分选最优 |
| `"auto"`（str，默认） | `"auto"` | `select_model()` 在全部模型中打分选最优 |

列表与 `"auto"` 都只产出**一个** task / 一个结果，区别仅是候选池大小；列表里若含未知或与当前任务类型不符的 id，`select_model()` 抛 `invalid_params`。**单个 id 的精确路径同样会过 `supports(req)`**：auto/列表路径靠 `supports()` 过滤候选，但直接点名的模型若与任务类型 / 能力不符，否则会让 `build_payload()` 里的 `assert` 泄漏成裸 `AssertionError`——因此 `resolve()` 在此也校验，不通过则抛带 `model_id` 的 `invalid_params`（追加通用的「调整参数或换模型」提示）。

`ModelRouter.select_model()` 对候选模型打分，最高分获选：

```
基础分（quality_tier）:
  fast   → speed_tier × 2 - cost_tier
  best   → quality_rank × 11 + cost_tier × 2 + speed_tier - cost_tier
  balanced → speed_tier - cost_tier

加分项:
  图像请求有 reference_images 且 tasks 含 multi_image_fusion/multi_image_group → +3
  图像请求 n > 1 且模型按 n 出图（tasks 含 multi_image_group，或 max_images_per_request > 1）→ +3
  视频请求有 reference_images 且 tasks 含 reference_to_video → +3
  视频请求有 reference_videos 且 inputs.reference_videos.role == reference → +3
    （否则）有 reference_audios 且 tasks 含 reference_to_video → +3
  中文 prompt 且模型是 doubao-seedream-* → +2

同分时依次比 auto_priority、adapter_id 字母序（后者是确定性兜底，不依赖文件系统遍历顺序）
```

**`auto_priority` / `quality_rank` —— 把「谁是默认」写出来，而不是让字母表决定。** 打分只看 `speed_tier` / `cost_tier` 两个 1-5 的粗档，而十个图像模型里八个都是 `speed=3, cost=2`，于是整族同分、真正的选择器变成了 `sorted(adapter_id)`：`doubao-seedream-4-0` < `4-5` < `5-0-lite` < `5-0-pro`，`model="auto"` 每一次都把请求交给**最老**的那个，而这件事在任何一份配置里都写不出来也读不出来。两个字段各修一半：

- **`auto_priority`（缺省 0）**：同分时的显式偏好。当前 `doubao-seedream-5-0-pro: 2`（图像默认落点）、`doubao-seedream-5-0-lite: 1`（Pro 被 `supports()` 排除时的兜底 —— 3K/4K、联网搜索都是 Pro 没有的能力；组图 `n>1` 不排除 Pro，靠 `n>1` 的 +3 加分让位）、`doubao-seedance-2-0-fast: 2`（视频 fast 档的默认落点）。**它是排序的第二关键字，不是加分项**（`router.selection_key`）：加进总分就会压过真实的分差 —— 视频默认落点的 priority 2 会在 best 档反超 `kling-v3-omni` 高一分的旗舰代理，把一次 best 请求交给一个因为「快」才被选中的模型。作为第二关键字，它只在第一关键字沉默时开口。
- **`quality_rank`（缺省 0，仅 best 档生效）**：显式的旗舰声明。此前 best 用 `cost_tier` 当质量代理（「越贵≈越优」），排的其实是**计费档**而非产出质量 —— 于是同一个模型的 premium 服务档（`cost_tier=4`）能压过真正的新旗舰。当前 `gpt-image-2: 3`（图像 best 首选）、`nano-banana-pro: 2`（首选被 `supports()` 排除时接替）、`doubao-seedance-2-5: 3`（视频 best 首选 —— 30 秒单段直出、50 个参考素材、多语种旁白，`cost_tier` 却比 `kling-v3-omni` 低一档，代理排不出来）。**代理并未废除**，仍作用于未声明 rank 的模型，两个 rank 都被 `supports()` 排除时次序照旧（视频仍回到 `kling-v3-omni`）。一个 rank 步长记 11 分，高于 `cost_tier + speed_tier` 的理论最大值 10，故任何已声明的 rank 必定压过未声明者，rank 之间的次序也绝不会被价格差翻转。

- **`default_for`（缺省空集，按 quality_tier 分档）**：**显式声明的默认落点**，是 `selection_key` 的**第一关键字**，压过分数。当前 `cfgpu-minimax-h3: [balanced]`（视频）、`gpt-image-2: [balanced]`（图像）。

**它和 `auto_priority` 看着像，强度是故意不同的。** `auto_priority` 是同分内的 tie-break，只能在启发式**已经打成平手**的模型之间挑，表达不了「我们定了」，只能表达「启发式沉默时优先这个」。而把一个决定编码成默认落点，另一条路是**把 `speed_tier`/`cost_tier` 掰到启发式同意为止** —— 那会污染输入：这两个字段喂的是**每一档**的分数，为赢下一档而掰的数会悄悄挪动另外两档，且 YAML 从此写着一个不成立的价格或时延。`default_for` 把「估计」和「决定」分开放。

`MiniMax-H3` 就是这么来的：它诚实的 speed 3 / cost 1（480P 输出 0.1 元/秒、默认 768P 输出 0.2、2K 输出 0.5）在 balanced 档记 2 分，与 `doubao-seedance-2-0-fast` / `cf-imagine-video` / `wan-video-fast` **打平而非胜出**，平局再落到 `auto_priority`，那里 `doubao-seedance-2-0-fast` 已经声明了 2。也就是说启发式无论如何都不会自己落到这里，于是路由决定写成路由决定。**反过来说，`cost_tier` 也不是这条路由的机关**：它只是当前价格声明，输入视频与图片另按相同分辨率档位计费。

`gpt-image-2` 是第二例（2026-09-09），理由不同：它在 balanced 档记 1 分，与整个 Seedream 家族的旧成员打平，平局本来是 `auto_priority` 能解的。解不了的是中文 —— `_score` 给每个 `doubao-seedream` 加 2 分，于是中文 prompt 下 5.0 Pro 记 3 分、直接在**分数**这一关就赢了，`auto_priority` 作为第三关键字根本轮不到开口。一个英文成立、中文翻盘的默认不是默认。同样只声明 `balanced`：`fast` 现在由速度 5、成本 1 的 `doubao-seedream-5-0-flash` 自然胜出；`best` 本就由 `quality_rank: 3` 落在这里，是另一个字段的另一次声明，两者互不代表。

**`n > 1` 不再是例外。** `gpt-image-2` 声明 `max_images_per_request: 10`（独立多张，不是组图，所以不声明 `multi_image_group`），接受 `n=1`–`10`，且 `GptImage2Adapter.build_payload` 将这个值原样上送；`n` 是输出张数上限，模型可能少于请求值。Seedream 的同名参数也是组图的张数上限。`reference_images` 则是另一个维度：`gpt-image-2` 有 `image_to_image` 且 `_finalize_payload` 确实把参考图发上去了，多张参考图同样原样下发，因此声明了 `multi_image_fusion`（Nano Banana 继承同一声明）。

**按档划分是它的安全属性，不是装饰。** 「谁是默认」对不同的问法本就有不同答案：日常请求想要的模型，未必是调用方点名要快时想要的那个。`MiniMax-H3` 只声明 `balanced`，所以 `fast` 仍归 `doubao-seedance-2-0-fast`（6 分，确实更快），`best` 仍归 `doubao-seedance-2-5`（`quality_rank`，39 比 6）。**也不是钉死**：它只在 `supports()` 已经放行的候选里生效，720p/1080p 或超过 15 秒会让 H3 在读到这个字段之前就出局，兜底自然接手。`selection_key` 的 `quality_tier` 参数**没有缺省值** —— 它现在决定第一关键字，漏传会得到一个看起来仍然合法、实际排错了的次序。

**默认落点必须接得住最朴素的那次调用。** `generate_video(prompt=...)` 不带其它参数时 `aspect_ratio` 是 `adaptive`，而 MiniMax 的文生视频恰恰拒绝 `adaptive` —— 若把它当成 `supports()` 里的硬错误，这个模型就会在**它正要当默认的那种请求形状上**被悄悄剔出候选集，每次都落到亚军身上且毫无迹象。所以 `adaptive` 在 `build_payload` 里被替换成 `16:9`（`_T2V_DEFAULT_RATIO`，与 `WanVideoAdapter` 把不支持的比例映射到 16:9 是同一处理），`validation_corrections` 把这次替换报进 `corrected_args`。只有文生视频这么做：参考素材生视频里 `adaptive` 本就是上游默认值且合法，在那里替换等于越过素材自己的画幅。`test_video_default_needs_no_arguments_beyond_a_prompt` 钉住这条。

**三个字段都随 `extends` 继承**，和其它 YAML 字段一样 —— 而 `gpt-image-2` 正是整条 nano-banana 链的父节点、`doubao-seedream-5-0-lite` 是 4.0 / 4.5 的父节点，所以不该继承的变体必须在自己的 YAML 里显式清零（`nano-banana-2` / `-pro-official` / `-pro-premium` 的 `quality_rank: 0`，`doubao-seedream-4-0` / `4-5` 的 `auto_priority: 0`，以及 `nano-banana-2` 的 `default_for: []` —— 这一处清零覆盖整条子树：`-pro` extends 它、`-pro-official` / `-pro-premium` 又 extends `-pro`，不清的话四个模型会一起声明自己是 balanced 默认，五个声明再落回分数决胜，正好退回 `default_for` 要取代的那种偶然次序，且全程不报错）。两个 Seedance 声明都落在 `wan-2-0` 链的叶子上（`2-0-fast` / `2-5` 无子节点），故无需清零 —— 但若日后有模型 `extends` 它们，这一条同样适用。漏掉一处不会报错，只会让一个没人提名的模型悄悄升上首选。`test_declared_ranks_are_not_inherited_down_the_extends_chain` 钉住这组解析后的值。

**`n > 1` 的加分是必需的，不是锦上添花。** 5.0 Pro 是图像默认落点，却是唯一没有 `multi_image_group` 的 Seedream，而 `n` 对没有该能力的模型是**静默忽略**的兼容提示（见 Seedream 组图一节）—— 请求四张、拿回一张、没有任何报错。所以这一条与参考图加分同权，把组图请求从默认落点上引开。一个已知的次序：`quality_tier="best"` 的 rank 权重高于它，best + `n>1` 仍会落到 `cf-image-2` 并只回一张图 —— best 是调用方显式点的名，rank 让路给一个静默降级更糟。

这意味着：默认 balanced 模式下，低成本高速模型优先（同分则按 `auto_priority`）；中文 prompt 会偏向 Seedream；有参考媒体时优先选择支持多模态参考的模型。

### 3.4 Provider —— 模型可以不来自 CFGPU

`adapter.yaml` 的 `provider` 字段决定这个模型走哪个上游 API。缺省 `cfgpu`，即 CFGPU 平台本身；这也是本字段出现之前所有模型的取值，所以不写 `provider:` 的行为与从前完全一致。

额外的 provider 在 config.yaml 的 `providers:` 段声明：

```yaml
providers:
  comfy:                          # 自建 comfy-gateway（MiniMax H3 本地权重）
    base_url: https://<gateway-host>/v1
    auth_scheme: raw              # 裸 token，不是 `Bearer <t>`
    token_env: COMFY_GATEWAY_TOKEN
    http_timeout: 60
  cfgpu-daily:                    # CFGPU 日常环境（示例：CFGPU 的另一台主机）
    base_url: https://<daily-host>/userapi/v1
    auth_scheme: bearer
    token_env: CFGPU_DAILY_API_TOKEN
    http_timeout: 120
```

`cfgpu` 这个 provider **不在这里声明**，它由顶层 `cfgpu_api:` 段合成 —— 否则 `base_url` 就有了两个可以互相打架的来源。

**CFGPU 自己的日常环境仍然是「另一个 provider」，不是内建的那个。** 不同主机、不同凭据，于是下面第 2 条对它同样成立：`cfgpu-daily` 不读调用方逐请求带来的 Authorization，只认 `CFGPU_DAILY_API_TOKEN`，所有调用方共用这一份凭据。模型从日常环境搬到生产 CFGPU 时，把该模型 `adapter.yaml` 里的 `provider:` 改成 `cfgpu` 就是整个迁移 —— 前提是它的 `endpoint` / `poll_endpoint` 从一开始就写 CFGPU 的统一视频路由（`/video/generations`、`/video/tasks/{task_id}`），而不是上游原生的路径。MiniMax-H3 已经走完这一步（2026-09-03），现在挂在内建的 `cfgpu` 上，逐请求令牌因此对它生效；目前没有模型再用 `cfgpu-daily`。

三条不显然的约束：

**1. provider 没配 → 模型根本不注册。** `AdapterRegistry._has_provider()` 在加载时丢掉这类模型：注册了的话它会进 `list_models` 和工具 schema 的 `model` 枚举，`model="auto"` 就可能把一次真实生成路由到一个我们既没有地址也没有凭据的主机上，而失败发生在调用方已经选定模型之后。丢掉它等于说实话：这个部署上没有这个模型。启动日志会点名缺哪个 provider，免得"加了 YAML 但模型没出现"变成一场无头案。

**2. 非 cfgpu 的 provider 不读请求 ContextVar，也不回退 `CFGPU_API_TOKEN`。** 多租户 HTTP 模式下，ContextVar 里那个 token 是**调用方的 CFGPU 凭据**，它是发给 CFGPU 的。原样转发给另一台主机，等于把用户的 CFGPU 凭据交给了一个第三方，而对方无从知道自己不该拿到它。所以 `CFGPUClient` 有 `use_request_token`，只有 cfgpu provider 为真；其余 provider 的凭据**只**来自各自的 `token_env`。`token_env` 若写成 `CFGPU_API_TOKEN`，配置加载期直接报错。

**3. `TaskManager` 接的是 client **解析器**，不是 client。** 因为轮询路径上 provider 是**读完 DB 行才知道**的：

```
service/task.py   tm = TaskManager(client_for, repo)
                  task = await tm.status(task_id)    ← 只有一个 task_id
                  ...                                 ← 到 registry.get(task.adapter_id) 才知道是谁
```

`task_status` / `task_wait` 只拿得到 task_id，提前选定的 client 对任何非 CFGPU 模型都会是错的。单上游的调用方（以及测试）用 `task_manager.single_client(c)` 包一层。

---

## 4. 分层架构

### 完整请求路径（以 `generate_image` 为例）

```
用户 / LLM / CLI
    │
    ▼
tools/generate.py::generate_image()     [Mode A]
agent/dispatcher.py::dispatch_tool()    [Mode B]
cli/cmd_generate.py::image_cmd()        [Mode C]
    │ 参数透传
    ▼
service/image.py::generate_image()
    │
    ├─ config.get_registry()
    │      └─ AdapterRegistry（YAML + Python 类，已加载）
    │
    ├─ ModelRouter.resolve(req)         按 req.model 形态分发：
    │      ├─ get_adapter(model)            model 为单个 id
    │      └─ select_model(req, allowed)    model 为列表（受限候选）或 "auto"（全部）
    │          └─ adapter.supports(req) + _score(adapter, req)
    │
    ├─ config.get_client()             CFGPUClient（单例）
    ├─ config.get_db()                 aiosqlite 连接（单例）
    │
    ▼
TaskManager.create(adapter, req)
    │
    ├─ render_for(adapter, req)        [[句柄]] → 该模型方言的标签（图片工具：图N，同 resolve_image_refs；
    │                                  generate_video：按 prompt_dialects.yaml 渲染）；结果只进 payload
    ├─ adapter.build_payload(req)      统一 schema → CFGPU API 格式（有 regions 时由区域 adapter 一并渲染）
    │
    ├─ insert_task(request_id or uuid4, "submitting")   ← ★ 行先落，POST 后发
    │      └─ 主键冲突 = 重复投递 → 直接返回既有行，不再 POST（不二次计费）
    ├─ update_task("dispatching")      越过这条线「从未发出」不再可证
    │
    └─ asyncio.shield(_dispatch(...))  已计费的写回不进调用方的 cancel 作用域
           ├─ [is_async=false] post() → parse_response() → update succeeded
           └─ [is_async=true]  post() → 取上游 task_id → update pending + upstream_task_id
    │
    ▼ （wait=True 时继续）
TaskManager.wait(task, adapter, req)
    │
    └─ 轮询循环（指数退避）
           CFGPUClient.get(poll_endpoint) → adapter.parse_response() → DB 更新
    │
    ▼
service 返回 dict → 访问层格式化 → 用户
```

**prompt 占位符在 `build_payload` 之前统一解析。** `image_refs` 的字段说明对所有模型承诺
`[[<句柄>]]` 会被渲染成该图的序号，但过去只有区域渲染（`render_prompt`）在兑现，而它只在
三个读区域的 adapter 里、且仅当同时传了 `regions` 时才运行——其余情况句柄原样上行，模型看到
的是字面 `[[own]]`，照常出图、照常计费（曾在 cf-image-2 上发生）。现在 `TaskManager` 的两个
入口（`create()` 与 `validate_request()`）都先调 `regions.resolve_image_refs(req)`，没有
adapter 需要自己记得。带 `regions` 的请求原样放行：`supports()` 已把它限定在区域 adapter，
那里句柄与标记必须一次性渲染，因为「既是句柄又是标记名」的歧义只有两者同时可见才能发现。

**视频参考素材按模型方言渲染**（`adapters/dialect.py` + `adapters/prompt_render.py`，设计见
`docs/template-library-and-dialect.md` §4）。`generate_video` 接受 `image_refs` / `video_refs` /
`audio_refs`，prompt 里写 `[[句柄]]`，`render_for` 按 `adapter.yaml` 的 `prompt_dialect:` 渲染成
`图片1` / `<Picture 1>` / `视频1 视频2 图片3`（万相 2.7 r2v 跨类型连续编号）/ `character1` / `[Image 1]`
/ 自然语言。方言对调用方完全不可见：不进 schema、profile、card、错误文案；渲染后的 prompt 只在
`structuredContent.payload`，任务行另存 `_prompt_dialect` 与 `_prompt_source`（对外剥离）。
「某类素材该模型无法点名」与「`required` 方言下有参考素材没被点名」（H3 r2v 会静默忽略并照常计费）
在 `supports()` 里拒绝，`model="auto"` 因而会绕开；手写模型标签只附 `prompt_note` 提醒，不拒绝。

**分镜、台词、画面文字、声景同样走统一写法**（P2，`adapters/prompt_markup.py` 解析成与模型无关的节点）：
`[[shot 0-3]]` / `[[say S1: 原话]]` / `[[text: 文字]]` / `[[sound: …]]` / `[[music: …]]`。语法错误、镜头时间
倒序或重叠、镜头超出显式给定的时长属于模型无关的问题，在 schema 层拒绝；没给时长时镜头超出该模型的默认时长、方言写不出某个标记属于 per-model 问题，在
`supports()` 拒绝。prompt 字数从不拒绝：模型卡上的上限（如 Seedance 500 汉字）只是建议，不是硬约束。
方言决定写法：Seedance `[0-3秒]：`，万相 `第1个镜头[0-3秒] `，自然语言兜底 `0–3 秒：`；H3 改用官方字段布局
（`integrated_multimodal_description` / `overall_soundscape` / `non_diegetic_music`，r2v 用 `detailed_description`），
`[Shot N] At MM:SS.mmm,` 切镜、`(S1) says: <d>[Chinese] …</d>` 台词，并按首帧/尾帧推出 I2VA / FL2VA / L2VA 模式头。
调用方没写的声景字段直接省略、不填 `N/A`（官方指南里 `N/A` 表示全程无声）。`render_for` 顺带推出两个请求事实：
D-DL10（带 `[[...]]` 且调用方未设置时，万相 2.7 的 `prompt_extend` 发 `false`；`prompt_extend` 因此改成三态）与
万相 2.6 两个以上镜头时补 `parameters.shot_type=multi`（调用方设置过的一律不覆盖）。视频调用里手写的镜头头、
时间段或台词标签只附 `prompt_note` 提醒，不拒绝。`generate_image` 只认 `[[text: 文字]]`（渲染成 `"文字"`，在区域渲染之前），
其余结构标记在图片上拒绝。模板库正文也可以带这些结构标记（素材仍用 `[槽位]`），构建时用同一个解析器校验。

未解析的 `[[...]]` **fail closed**（`invalid_params`，列出本次可用的占位符）。`[[...]]` 不会
出现在正常行文里，剩下的必然是写错的句柄/标记；原样发出只会得到一张看似合理、已计费的错图。
在 `create()` 里它发生在写行之前，所以既不落行也不 POST；`validate_only` 同样能免费拦下。
测试：`tests/unit/test_regions.py`（`test_every_image_model_resolves_handles_without_regions`
逐个模型断言 payload 中不再含 `[[`）。

一次请求里所有未解析的占位符**一起报**（`original.placeholders`），不在第一个就返回——只报第一个，调用方每改一个
占位符就多一轮。一个可解析的都没有时，提示同时点出两条解析途径：图片参数 + 同序等长的 `image_refs`，以及带
`label` 的 `regions`，并说明「只写在 prompt 里不算传入」。只说「请传 image_refs」会把一个连图片都没传的调用方
引到错误的字段上（2026-11 现网：`understand_vision` 不带 `images`、`regions=[]`）。

### 单例资源（`config.py`）

`get_settings()` / `get_registry()` / `get_client()` / `get_task_repository()` 均为模块级单例，首次调用时初始化，后续调用直接返回已有实例。这避免了每次请求重新建立 HTTP 连接、重新解析 YAML 或重开数据库。

- `get_settings()` 从 config.yaml 加载配置（`settings.py`）。
- `get_client(provider="cfgpu")` **按 provider 各持一个实例**（各自一个连接池），见 §3.4。默认 provider 的 `CFGPUClient` **不持有 token**——共享连接池，token 逐请求从 ContextVar 解析；`base_url`/超时来自 settings。非默认 provider 的 client 反过来：只认自己 `token_env` 里的服务端凭据，不看 ContextVar。`client_for(adapter)` 是给 `TaskManager` 用的解析器。`close()` 关闭全部 provider 的 client。
- `get_task_repository()` 按 `task_db.url` 的 scheme 选择 `SqliteTaskRepository` 或 `PostgresTaskRepository`（`client/repository.py`）。取代了旧的 `get_db()`。该单例的初始化是 `async` 且首调时有 `await`，因此用 `asyncio.Lock` + 双重检查保护：否则一批并发工具调用会各自看到 `_repo is None` 并同时建仓库 / 跑 schema 迁移，撞上 Postgres `CREATE TABLE` 的目录竞争（`pg_type_typname_nsp_index` 唯一键冲突 → `duplicate key (tasks)`）。跨实例同时启动的竞争由 alembic 迁移环境里的事务级 advisory lock（`pg_advisory_xact_lock`，`migrations/env.py`）串行化，输家随后逐条跑成空操作。见 §「schema 迁移」。

**请求头里的 `Accept-Encoding` 是写死的**（`cfgpu_client.ACCEPT_ENCODING = "gzip, deflate"`，逐请求随 `Authorization` 一起注入）。不写的话 aiohttp 会按**宿主机上恰好装了哪些可选编解码器**来生成这个头（`_gen_default_accept_encoding()`：`HAS_BROTLI` 为真就追加 `br`，`HAS_ZSTD` 为真就追加 `zstd`），于是线上的 wire 格式取决于部署环境的间接依赖。触发它的是一个挂在 Cloudflare 后面的上游（已下架的 `submodel` provider），客户端一声明 `br` 它就 brotli 压缩 JSON 返回；解压一旦失败，`http_parser` 抛的 `ContentEncodingError` 会在 payload 层被包成 `ClientPayloadError`，落到 `_request()` 的 `except aiohttp.ClientError` 上，最终变成一条 `网络请求失败：400, message:\n  Can not decode content-encoding: br` —— 而任务在上游其实好好的。`wait()` 会把它当可重试错误吞掉（连续 N 次才放弃），但 `task_status` 只轮询一次，一次就直接报给调用方。这里的 body 全是几百字节的 JSON（task 信封、URL），gzip 足够且由标准库支撑，固定这个集合等于零成本地让 wire 格式在所有宿主机上一致。测试：`test_accept_encoding_excludes_brotli`。

程序退出时必须调用 `await config.close()`，以关闭 `aiohttp.ClientSession` 和 task 仓库（SQLite 连接 / Postgres 连接池）。各访问层各自负责调用：CLI 在 `_run()` 的 `finally` 中调用；stdio MCP server 通过 FastMCP 的 `lifespan` 上下文在关闭阶段调用。**不能用 `atexit` + `asyncio.run()`**——那会新建事件循环去关闭绑定在 server 原循环上的 `ClientSession`，触发 "Event loop is closed" 告警；lifespan 在 server 自身的事件循环内退出，确保 session 在它被创建的同一循环上关闭。

**streamable-http 下的清理差异**：`streamable_http_app()` 用 session manager 的 lifespan 覆盖了构造器 lifespan，且后者在 stateless 模式下每请求运行一次——因此共享单例**不能**在 `server._lifespan` 里关（已加 `transport == "stdio"` 门控）。HTTP 进程级清理由 `http_app.RequestContextMiddleware` 在 ASGI shutdown 终态（`lifespan.shutdown.complete` 或 `lifespan.shutdown.failed`）统一 `config.close()` 一次；清理在转发该消息**之后**执行并包在 try 中，避免缓慢或抛错的 `close()` 阻塞 uvicorn 关停。

---

## 5. 模型系统

### 5.1 Adapter 类层次

```
ModelAdapter (ABC, adapters/base.py)
    │
    ├── GenericAdapter            YAML 驱动，适合 payload 结构简单的模型
    │       └── 通过 payload_mapping DSL 把 req 字段映射到 API 字段
    │
    ├── _AsyncImageBase           共享 data-wrapped 响应处理 + _finalize_payload()
    │       ├── GptImage2Adapter      gpt-image-2；resolution（1K→""）、quality_tier → quality
    │       └── NanoBananaAdapter     nano-banana-2 / nano-banana-pro（extends 链）；resolution → image_size
    │
    ├── SeedanceVideoAdapter           手写 Python，处理复杂 content 数组构建
    │       └── 同时服务 wan-2-0 和 wan-2-0-fast（通过 extends 链）
    │
    ├── SeedreamAdapter           手写 Python，处理 resolution×ratio → size 映射
    │
    ├── WanImageAdapter           手写 Python，万相 2.7 图像（同步，DashScope 风格 input/parameters）
    │       ├── content 数组：1 个 text + 0-9 个 image，图片顺序即 prompt 里的「图N」序号
    │       ├── size 是算出来的精确像素对（分隔符 `*`）：每档总像素预算内的最大整数倍，宽高比精确
    │       ├── 组图走 enable_sequential + n（两个键永远一起发；只发前者上游默认 n=12）
    │       └── 唯一的结构化区域方言：regions → parameters.bbox_list（原图绝对像素，逐图对齐补 []）
    │
    ├── HappyHorseVideoAdapter    手写 Python，DashScope 风格嵌套 payload
    │       ├── input.media 数组 + parameters 对象；大写状态码归一化
    │       └── 两个端点键名大小写不一致：创建响应 snake_case（output.task_id / task_status），
    │           轮询响应 camelCase（output.taskId / taskStatus / videoUrl）——两种都读
    │
    ├── WanVideoAdapter           手写 Python，万相 2.6/2.7 视频家族（基类=wan2.7-i2v）
    │       ├── 请求用 HappyHorse 风格 input/parameters（轮询用 Seedance 标准响应 content.videoUrl）；input 由 _build_input 钩子构建
    │       ├── 万相 2.7（media 数组）：WanVideoR2VAdapter / WanVideoT2VAdapter / WanVideoEditAdapter（type=video+reference_image）
    │       └── 万相 2.6（扁平 input 字段，无 media）：Wan26VideoT2VAdapter / Wan26VideoI2VAdapter（img_url/audio_url）/ Wan26VideoR2VAdapter（reference_urls）
    │
    ├── KlingVideoAdapter         手写 Python，可灵 O1 的 flat payload
    │       ├── resolution×ratio → size 像素串、quality_tier → std/pro mode、with_audio → sound=on/off
    │       ├── 素材走两个并列数组：image_list[{image,type:first_frame|end_frame}]（无 type = 参考图）
    │       │   与 video_list[{video_url,refer_type:feature|base}]；refer_type=base（视频编辑）时不下发 seconds
    │       ├── 轮询响应把结果嵌在 taskResult.videos[].url（顶层 status=completed），parse_response 读该数组
    │       └── 同时服务 kling-video-o1 和 kling-v3-omni（通过 extends 链）
    │
    └── GrokVideoAdapter          手写 Python，Grok Imagine Video 1.5 的第三种视频 API 形状
            ├── 请求扁平 snake_case：prompt / aspect_ratio / video_length（字符串）/ resolution_name（小写）
            │   / refer_images[]（first_frame 与 reference_images 共用这一个图片槽位，首帧排第一）
            ├── 轮询响应包在 data 里（像异步图片模型），内部 camelCase：data.taskId / status / videoUrl
            ├── 按秒计费但响应无 usage，_build_usage 由 data.videoLength / resolutionName / aspectRatio
            │   组装出与可灵同形的 {duration, sr, ratio}
            └── 同时服务 grok-imagine-video-1-5 和 grok-imagine-video（通过 extends 链，API 形状相同、仅价格档位不同）
```

**选择 GenericAdapter 还是 Python Adapter？**

- API payload 是简单的字段映射（改个名字、加个常量）→ 用 `payload_mapping` YAML DSL，不写 Python
- 有复杂逻辑（条件分支、数组构建、特殊计算）→ 写 Python Adapter

### 5.2 YAML extends 继承

`wan-2-0-fast` 的 YAML 只需要写和父模型的**差异**：

```yaml
# wan-2-0-fast/adapter.yaml
extends: wan-2-0
adapter_id: wan-2-0-fast
cfgpu_model_id: wan-video-fast
cost_tier: 2
speed_tier: 4
poll_config:
  default_timeout: 300   # 只覆盖这一项，其他 poll_config 字段继承
```

`_merge_extends()` 的合并规则：
- 普通字段（字符串、整数）：子模型覆盖父模型
- dict 字段（`poll_config`）：**field-level merge**，子模型只覆盖指定键
- `extends` 字段在合并后**保留**在 merged dict 中——这是关键，`_instantiate()` 需要它来追溯父模型对应的 Python 类

### 5.3 Python Adapter 注册机制

```python
# adapters/seedance_video.py
@register_python_adapter        # 把 SeedanceVideoAdapter 注册到 _PYTHON_ADAPTERS["wan-2-0"]
class SeedanceVideoAdapter(ModelAdapter):
    adapter_id = "wan-2-0"
    ...
```

```python
# adapters/__init__.py
from cfgpu_mcp.adapters import seedance_video, seedream, async_image, happyhorse_video  # 触发 @register_python_adapter
```

`_instantiate()` 的查找顺序：
1. 在 `_PYTHON_ADAPTERS` 中查找 `adapter_id`（e.g. `wan-2-0-fast`）→ 未找到
2. 沿 `extends` 链**逐级向上**查找父 ID（`wan-2-0`）→ 找到 `SeedanceVideoAdapter`
3. 用 `SeedanceVideoAdapter.from_config(merged_config)` 实例化，此时实例的 `adapter_id`、`cfgpu_model_id` 等已被 merged config 覆盖

这就是 `wan-2-0-fast`、`doubao-seedance-2-0` / `-fast` / `-mini`、`doubao-seedance-2-5`、`doubao-seedance-1-5-pro` 如何复用 `SeedanceVideoAdapter` 的全部逻辑，不需要各自单独的 Python 文件。

第 2 步必须沿整条链向上走，而不是只看一层父级。例如 `nano-banana-pro-premium` → `nano-banana-pro` → `nano-banana-2`：只有 `nano-banana-2` 注册了 `NanoBananaAdapter`，中间的 `nano-banana-pro` 没有。若只查一层，孙级变体会 fallback 到 `GenericAdapter`，由于没有 `payload_mapping` 而构建出空 payload，导致 API 报 `model参数不能为空`。`_instantiate()` 因此接收完整的 `raw_configs`，以便逐级追溯 `extends`。

### 5.4 裁剪暴露面：`disabled_models` / `disabled_tools`

两个都在 config.yaml，都是**黑名单**，都是「省略 / null / `[]` = 全量」。

**`disabled_models`（模型）** 由 `AdapterRegistry._is_enabled()` 在 `load()` 期执行：命中的 adapter 干脆不注册，于是它同时从 `list_models`、工具 schema 的 `model` 枚举、以及 `model="auto"` 的候选集里消失——和 `_has_provider()` 丢弃不可达 provider 的模型是同一种手法（§3.4）。可以写 `model_name` / `adapter_id` / `cfgpu_model_id` 中任意一个，与 `registry.get()` 认的键一致。

黑名单而非白名单，是因为模型只增不减：「列出要排除的」在新增模型后依然表达运维本意，而白名单会把每个新模型默默挡在外面，直到有人想起来补一笔——这个失败是静默的。旧的 `enabled_models` 白名单已移除；config.yaml 里残留**非空**的 `enabled_models` 会在 `load_settings()` 直接报错（`_reject_enabled_models`），因为两者含义相反，静默忽略等于把本该关掉的模型全放出来；残留空值只警告，升级不会弄坏任何部署。

代码入口 `get_registry()` / `load_registry()` 仍保留 `enabled_models` 白名单参数（嵌入方常常明确知道自己只要哪几个），config.yaml 那侧只有黑名单。两者可同时给，先过白名单再过黑名单，**黑名单赢**。

禁用一个被别人 `extends:` 的父模型是安全的：`_merge_extends()` 读的是 `raw_configs`（原始 YAML），不是注册后的 adapter，所以父模型被禁用后变体照常继承它的字段和 Python Adapter 类。`test_disabled_parent_still_supplies_extends_fields` 钉住这一点。

**`disabled_tools`（MCP 工具）** 由 `server._apply_disabled_tools()` 在模块导入期执行，紧跟 `register()` 之后、三个 schema 注入器之前（给马上要消失的工具刷枚举和注解没有意义）。用的是 `ToolManager.remove_tool()`——**注销**而非从 `tools/list` 里隐藏，所以硬调一个被禁用的名字得到的是 "unknown tool"，而不是一个还活着的 handler。存在意义是「只做图的部署不该把视频/音频/理解工具塞进每一次模型上下文」。

未知的工具名**直接抛错**、启动失败：这个字段的全部意义是「某个工具不暴露」，而拼错却静默通过恰好等于没生效——正是运维写这行配置想避免的状态。这一层只作用于 Mode A；Mode B / C 直连 service 层，各自用 `get_anthropic_tools(tools=[...])` 筛选。

### 5.5 Model Card 合并

`get_model_card()` 读取 `card.md`，如果 `adapter.yaml` 中有 `extends` 或 `card_base`，则将变体的 card 与父模型的 card 合并：同名 `##` 节标题，子模型覆盖；子模型独有节，追加到末尾。

---

## 6. 任务生命周期

### 状态机

```
submitting ──► dispatching ──┬─[is_async=false]─► succeeded / failed
（POST 确定    （无法证明     │
  未发出）      未发出）      └─[is_async=true]──► pending → running → succeeded
                                                                   └→ failed
```

前两个状态是本服务自己的词汇，**不进 `_STATUS_MAP`**（那张表翻译上游状态，上游永远不会说这两个词），也不是终态。它们存在的唯一理由是把「这次提交到底发出去了没有」变成可判定的：

| 状态 | 对调用方意味着什么 |
|---|---|
| `submitting` | 行已落、POST 确定未发出。上游没有计费，**重发是安全的** |
| `dispatching` | POST 已派发、响应还在路上。上游**可能已计费**，不要直接重发，继续 `task_status`。响应一旦确定丢失（超时、传输错误、5xx），行立刻收敛为 `failed` + `submission_lost`（可重试），不会一直停在这里 |

代价是同步路径多一次本地 UPDATE，被一次 10–60s 的上游调用完全淹没。

同步模型（Seedream）从 `dispatching` 直接跳到 `succeeded`，不经过 `pending` / `running`。

判据点必须一起跟进，漏一处就是把新状态误读成别的东西：`list_running_tasks()` 要选中这两个状态（否则崩溃遗留的行没人收敛），`service/task.py` 的 `needs_repoll` 要**排除**它们（此时还没有 `upstream_task_id`，去轮询等于拿 request_id 问上游要一个它没见过的任务，404 会被读成任务失败），`wait()` 在这两个状态下改为**重读行**而不是轮询上游。

### Task 存储：可配置仓库（SQLite / Postgres）

task 状态通过 `TaskRepository` 接口持久化（`client/repository.py`），后端由 config.yaml 的 `task_db.url` 的 scheme 决定：

- `sqlite:///path` → `SqliteTaskRepository`（单实例 / stdio / CLI，WAL 模式）
- `postgresql://...` → `PostgresTaskRepository`（asyncpg 连接池；多实例水平扩展，`client/postgres_repo.py`，需 `[postgres]` 可选依赖）

`task_db.url` 支持 `$VAR` / `${VAR}` 形式从环境变量读取（`settings._expand_env`），便于把带密码的 DB URL 移出 config.yaml；引用的变量未设置时启动即报错，而非把字面量 `"$DATABASE_URL"` 传给驱动。

`load_settings()` 开头会调用 `_load_dotenv()`：若当前目录（或 `CFGPU_DOTENV` 指定路径）存在 `.env`，用 python-dotenv 注入环境，`override=False` 保证真实环境变量仍优先（`env > .env > config.yaml`）。python-dotenv 缺失时静默跳过，stdio 仍可零配置运行。`.env` 已在 `.gitignore` 中。

两个后端返回**完全一致的行结构**（JSON 列存 text，读时 `json.loads`），上层 `Task` / `_present` 对后端无感。

```sql
tasks (
    id               TEXT PRIMARY KEY,   -- 调用方的 request_id；没给才回落 uuid4
    adapter_id       TEXT,               -- 用于 task_wait 时重建 adapter
    status           TEXT,               -- submitting | dispatching | pending | running | succeeded | failed
    payload          TEXT,               -- JSON，原始 API 请求体
    result           TEXT,               -- JSON，NormalizedResult.to_dict()
    error            TEXT,               -- 失败原因
    created_at       REAL / DOUBLE PRECISION,
    updated_at       REAL / DOUBLE PRECISION,
    upstream_task_id TEXT,               -- 上游自己的 id（异步）。纯内部，绝不回给调用方
    model_used       TEXT                -- 公开模型名，供报表按模型分组
)
-- idx_tasks_status_created(status, created_at)、idx_tasks_upstream(upstream_task_id)
```

**主键是调用方的 `request_id`。** 这不是命名偏好，是恢复能力的前提：`request_id` 是调用**发出之前**就已知的唯一句柄，因此响应丢了它还在。行在 POST **之前**写入（`submitting`），POST 之前再推进到 `dispatching`——于是任何中断都留下痕迹，且痕迹能区分「确定没发出（重发安全）」与「无法证明没发出（别直接重发）」。这两条以前都不成立：同步模型的行要等 POST 返回才出现，中断的结果是**已计费、零痕迹**。详见 `request-id-durability.md`。

`upstream_task_id` 是这次改动的另一半：主键让给了 `request_id`，上游 id 就得有自己的列。它只用来拼轮询 URL（`poll()` 读 `upstream_task_id or id`，`or id` 是给存量行的——那些行的 `id` 本身**就是**上游 id，不回填），**不出现在任何对调用方的返回里**。调用方与本服务之间只有一个 id。

`model_used` 是 `adapter_id` 的冗余投影（两者一一对应），纯为报表存在：行现在先于 POST 落库，终态行的 `updated_at - created_at` 因此是真实的端到端时延，这一列让「按模型统计生成耗时」不必 join 注册表、也不必暴露内部 `adapter_id`。

DB 的作用：`task status <task_id>` / `task wait <task_id>` 需要在进程重启后仍能查询和恢复任务。如果只在内存中存储，异步工作流（`--no-wait` / `wait=false` 后稍后查询）就无法工作。

**多进程 / 多实例共享**：stdio 下每个 agent spawn 独立 server 进程，但共指同一 SQLite 文件（`~/.cfgpu/tasks.db`，WAL 支持并发读 + 单写）；需进程隔离则各设不同 `task_db.url`。streamable-http 多实例水平扩展时改用 Postgres，所有实例共指同一库——本地 SQLite 文件无法跨实例共享。

### schema 迁移（alembic）

**alembic 是所有持久化存储 schema 的唯一权威**（`src/cfgpu_mcp/migrations/`）：文件型 SQLite 与 Postgres 都归它管，schema 的每一次变更都写成一条 revision。仓库的 `connect()` 在建连接池 / 开库**之前** `await ensure_schema(url)`（`client/migrations.py`），因此不存在「代码已升级、库还差一版」的窗口。

在连接期跑而不是做成部署步骤，是沿用这个服务本来的行为（以前是每次启动跑 `CREATE TABLE IF NOT EXISTS`）：实例由 systemd 各自重启，没有一个可以挂手工 `upgrade` 的协调点。由此带来的并发由 `migrations/env.py` 里的 `pg_advisory_xact_lock` 串行化——它取在 alembic 自己的事务里，覆盖整轮 upgrade，提交即释放。手工跑仍然可用，大迁移应当这么做：

```bash
DATABASE_URL=postgresql://... alembic upgrade head    # env.py 自己翻译成 async driver
alembic history
```

三条实现上的取舍：

- **迁移环境是异步的，两种方言都是**（`sqlite+aiosqlite` / `postgresql+asyncpg`）。本项目只声明了这两个驱动，让迁移另外拖一个 psycopg2 进来不值得。`ensure_schema` 因此把 alembic 放在工作线程里跑（`asyncio.to_thread`）——`env.py` 里的 `asyncio.run` 需要一个自己没有事件循环的线程。
- **每条 revision 都是**「先查再做」**的**。所有现存部署都已经有 `tasks` 表却没有 `alembic_version` 行，guard 让 `upgrade head` 直接把这类库纳管，不需要运维判断它「实际上处在哪一版」，也不需要 stamp。
- **`:memory:` 不走 alembic**：每条连接就是一个独立的库，对着第二条连接跑迁移只会建出一个立刻被丢掉的库。它由 `client/db.py` 里保留的那份 DDL 直接建在 head 上。两份描述同一个 schema 必然漂移，所以 `test_migrations.py::test_migrated_schema_matches_the_in_memory_bootstrap` 分别建两个库逐列比对——只在一边加列会在那里失败。

**客户端驱动轮询**：`service/task.py` 的 `get_status()` 对**非终态的异步任务**（pending/running）或「已成功但 result 无 URL」的任务，做**一次**实时上游轮询并落库。这是 `wait=false` 客户端驱动模型的关键——每次 `task_status` 调用都带着调用方 token，服务端借它把异步任务往前推一步，无需为此挂住连接；客户端断开后凭 task_id 重连即可继续。仅对异步模型（`adapter.is_async`）执行——同步模型无 `poll_endpoint`，跳过。这次重查失败时**不阻断**，返回 DB 里的 stale 值，但「失败了却什么都不说」分三档：`auth` / `invalid_params` 直接抛（调用方可修，装成「还在跑」等于把人晾在那）；**不可重试**的错误（下架的 endpoint、上游会一直拒的 token）挂上 `last_error` 再返回未终态信封 —— 再查一次也是白查，只给一个 `status: "running"` 等于把调用方推进一个不会终止的循环，而任务本身确实还在上游跑，所以走 `last_error` 而不是 error 通道，与 `wait()` 对同一个错误的形状一致；可重试的（网络抖动、超时）才是原来那条静默路径，记一条日志、返回 stale，调用方下一步本来就是再查一次。非 `CFGPUError` 的异常（adapter 解析终态响应时崩了、仓储抖了一下）没有可信的分类，`retryable` 保守地留 `true`（绝不叫调用方停止轮询一个活任务），真正的信息是 `last_error` **出现了**：这个 running 是推断的，不是观测到的。

### 指数退避轮询

`_STATUS_MAP`（模块级常量）将上游返回的原始状态映射到内部状态（`succeeded` / `failed` / `running` / `pending`），经 `_normalize_status()` **大小写折叠 + trim** 后查表，避免每次 `poll()` 调用重建 dict。

**这张表的重点是那些「终态但不开心」的取值**（`canceled` / `cancelled` / `expired` / `rejected` / `timeout` / `unknown`），不是装饰：查不到的状态回落成 `running`，而对一个**终态**取值来说，这个回落就是一次无限轮询 —— 任务已经结束、上游永远不会再变，调用方却被告知继续查。此前只有 grok / happyhorse / wan_video 三个 adapter 各自手写了一份塌缩逻辑，三份列表已经开始漂移（只有 grok 认识 `cancelled`）；**没写这份逻辑的 adapter —— 包括跑在 base 实现上的整个 Seedance 家族 —— 完全没有防护**。同理，base 的 `extract_status()` 原样返回 `resp["status"]`，只有那三个 adapter 自己做了 `.lower()`，于是一个喊大写的上游（`"SUCCEEDED"`）会被读成 running，一条已经生成好的视频被永远轮询下去。

表里那些**在途同义词**（`queued` / `waiting` / `submitted` / `in_progress` / `not_start`）是为了相反的目的：它们让「这个状态**确实**没见过」变成一个有意义的判断 —— `_normalize_status()` 认不出时返回 `None`（不是 `running`），`poll()` 据此才敢把「未知状态 + body 里带失败原因」判成失败，而不必担心误杀一个只是把「排队中」拼成别的写法的活任务。认不出时还会打一条 `logger.warning` 点名该状态值：一个没人映射过的终态值，除此之外没有任何浮上来的机会。

```python
interval = base_interval                        # 默认 5s
while not done:
    await asyncio.sleep(interval)
    interval = min(interval * backoff_factor, max_interval)  # 最长 20s
```

每个模型的轮询参数在 `adapter.yaml` 的 `poll_config` 中配置，`SeedanceVideoAdapter` 还根据请求参数（时长、是否有参考媒体）动态延长 `estimate_poll_timeout()`。

**失败原因的提取（`_extract_error_message`）**：上游对「原因写在哪」毫无共识，故按形状逐个试探 —— 万相视频是顶层 `error`（成功时为 `null`，失败时是 dict 或字符串），MiniMax H3 嵌在 `task.error`，gpt-image-2 / Nano Banana 在 `data.error_msg`（如 Azure 安全系统拒绝），DashScope 形状的视频 API（HappyHorse、万相 2.6/2.7）则用 `output.code` + `output.message`（成功时两者为 `null`），两段都在时拼成 `code: message` —— code（如 `InvalidParameter.DataInspection`，即内容审核拒绝）常常是唯一说清「为什么」的一半，message 反而笼统。**顶层的 `message` 一律不读**：图片 API 即使任务失败也把它设成 `"success"`（那说的是「这次查询成功」），读了只会把失败报告成成功；`output.message` 是另一回事，它描述的是任务本身。全都取不到才回落到 `Task failed (upstream reported no error detail)` —— 这条兜底文案出现，意味着上游真的什么都没说，不是解析漏了。

**轮询失败 ≠ 任务失败。** 一次 poll 打不通，只说明这条 socket 有问题；任务在上游照跑不误。所以 `wait()` 会**吸收可重试的**轮询错误（`CFGPUError.retryable`），真正的边界是**轮询超时**（`estimate_poll_timeout()`），不是第一次网络抖动。

计数是**连续**的，一次 poll 成功即清零 —— 「每隔一轮抖一下」是上游慢，不是上游没了，不该累积成放弃。

之所以要这样：共置的 comfy-gateway 在上传产物时会冻住自己的事件循环（comfy-gateway PLAN.md D12），落在那个窗口里的 poll 必然超时。此前的行为是**直接判整个调用失败**——一条已经生成完的视频就此丢掉，而 `wait=True` 的调用方压根没拿到过 task_id，连补查都做不到。

**反过来也要成立：HTTP 200 + body 里的 error ≠ 轮询失败，那是任务的判决。** 传输层是成功的 —— 上游收到了这次 GET 并回了 200，body 就是**任务记录本身**，其中的 `error` 描述的是任务，不是这次调用。`CFGPUClient._request()` 过去对 200 body 里非空的顶层 `error` 一律抛错（对 POST 是对的：提交被拒，那确实是这次调用失败了），于是一条被上游判死的任务以 `CFGPUError` 的形态到达 `wait()`，正好落进上面那套「轮询失败要吸收」的逻辑里 —— 连吞 5 次后返回 `status: "running"` + `last_error`，而 `get_status()` 的单次重查更直接把它当 transient 记一条日志、返回 stale 的 running 行。结果是这条任务**在两个工具里都永远不会结束**：上游不会改主意，调用方被告知继续轮询。

（真实案例，2026-09-02：Seedance i2v 提交后上游回 `{"error": {"message": "The request failed because the output video may be related to copyright restrictions."}}`，调用方拿到 `error_type: "unknown"` / `retryable: true` / `status: "running"`。）

所以判定权交回给知道「任务记录长什么样」的那一层：`CFGPUClient.get(path, raise_on_body_error=False)` 是**只给轮询用的退出口**（默认仍然抛，POST 完全不变），`TaskManager.poll()` 拿到原始 body 后自己判。两个细节是有意的：

- **判据是「body 里有没有 error 对象」（`_has_body_error`），不是「能不能解析出原因」。** 这两件事必须分开：`_extract_error_message` 产出的是**给人看的原因**，它取不到是正常的（error 对象里只有 code，或者字段形状还没人映射过）；把终态判定挂在「解析得出原因」上，等于让一个没见过的 error 形状**静默地**当作运行中任务 —— 正是这条路径要终结的那种故障。判据与 client 原本抛错的条件逐字对齐，因此凡是过去会浮上来的响应，现在都收敛成终态失败，没有一条被吞掉。原因解析不出时错误文案带上响应截断（`_truncate_json`），既给调用方线索，也给下一个要教会 parser 这个形状的人线索。
- **不看 `status` 字段。** 这类 body 常常只有原因、根本没有 status，而回落成 `running` 会把它读成「运行中」—— 这就是 bug 本身。唯一的例外是 `succeeded`：已经交付了产物就不该被一个残留的 error 字段推翻，而「succeeded 但无产物」下面本来就有守卫接着。

同一个故障还能从另一侧到达：**状态查不到，同时 body 里带着失败原因**（DashScope 的 `output.code`、异步图片家族的 `data.error_msg` —— 都不是 client 当年会抛的那个顶层 `error`）。这一条也判失败，但**只在状态认不出时**（`_normalize_status()` 返回 `None`）生效，而不是「只要解析出原因就判死」：上游明确说 running / pending 就信它 —— 为一个残留的原因字段杀掉一个正在计费的活任务，比多轮询一个死任务糟得多。

测试：`test_poll_treats_an_http_200_body_error_as_terminal`、`test_poll_body_error_without_a_parseable_reason_still_fails_with_an_excerpt`、`test_wait_raises_task_failed_for_a_body_error_instead_of_reporting_running`、`test_get_status_converges_when_the_repoll_body_carries_an_upstream_error`，以及 client 侧的 `test_post_still_raises_on_an_http_200_body_error` / `test_get_raises_on_a_body_error_by_default`。

**这条推论走到底，就是「活着的任务永远不走 error」——`wait()` 只为真正 `failed` 的任务抛错。** 它返回 `WaitOutcome(task, last_error)`，三条任务仍然活着的退出路径都返回而不抛：

| 退出路径 | `last_error` | 含义 |
|---|---|---|
| 等待预算耗尽 | 无 | 轮询一路正常，任务就是还没做完 |
| 连续 `MAX_CONSECUTIVE_POLL_FAILURES` 次失败放弃 | 有 | 上游够不着，任务状态未知 |
| 遇到不可重试的轮询错误（token 失效等） | 有 | 同上，且不会自愈 |
| 连续 `MAX_CONSECUTIVE_POLL_FAILURES` 次非 `CFGPUError` 异常（重读任务行时仓储不可达、解析崩溃） | 有（`unknown`，`retryable: true`） | 没有可信的分类，按可重试的轮询失败计数；此前直接抛出，被 MCP 包成无 `error_type` 的 `error: true`，活任务被读成终态 |

在这之前还有一步：`task_status` / `task_wait` 先要读出任务行（`service/task.py::_read_task`）。行**不存在**是答案（`invalid_params`）；行**读不出来**（仓储不可达、连接池耗尽、查询失败）不说明任务任何事，返回 `status: "running"` + `last_error{error_type: "unknown", retryable: true}`。状态填 `running` 而不是猜一个存储值，因为它不会诱导重发（`submitting` 等于告诉调用方重发安全，这里无从得知）。

`task_status` 的单次重查按同一套判据分档（见上文「客户端驱动轮询」），所以「我有一段时间没看见这个任务了」在两个工具里是同一个形状 —— 调用方不必因为换了个工具就换一套读法。

理由是「等待超时」是**等**的属性，不是**任务**的属性：任务已创建、正在跑，调用方的下一步（`task_status(task_id)`）与 `wait=False` 完全相同，因此返回同一个信封才是诚实的。此前把它报成 `error: true`，逼得每个调用方都要用 `error_type` × `task_id` 反推「这到底结束了没有」——而 `task_failed`（带 task_id、确实终态）和 `timeout`（带 task_id、还活着）在这张真值表里长得一模一样。

`last_error` 回答的是**「为什么这次没等到结果」**，不是「任务怎么了」，故：

- **键名不叫 `error`**，也不带 `error: true` —— 顶层 `error` 是终态判据，嵌套一个同名键会招来按键名探测的误判。
- **保留 `error_type` 而非只给一句 message** —— 它决定下一步动作：`auth` 要先修凭据再轮询，`timeout` / `unknown` 直接再轮询。只给字符串等于逼调用方解析文本做控制流。
- **字段的有无本身就是信号**：没有它 = 我一直在正常观察，任务确实在跑；有它 = 我有一段时间没看见了，`status: "running"` 只代表**未观测到终态**。少了这个区分，一个坏 token 会让调用方拿着它无限轮询下去。
- 其中的 `retryable` 收窄回唯一正确的含义：**再调一次 `task_status` 有没有希望**。它不再兼职「重发整个请求安全吗」——活任务已经不会以 error 形态出现了。

凡是放弃的路径仍然必须带回 `task_id`（`e.original.setdefault("task_id", task.id)` 保留），它是 `wait=True` 调用方唯一的补救入口。测试：`tests/unit/test_result_contract.py`。

---

## 7. 错误处理

### CFGPUError 的两条识别路径

```python
CFGPUError.from_http_response(status, body)
    # 路径1：从 body 的 error.code 识别（优先）
    body = {"error": {"code": "quota_exceeded", "message": "..."}}
    → error_type = "quota_exceeded"

    # 路径2：从 HTTP status 识别（fallback）
    status = 401 → error_type = "auth"
    status = 429 → error_type = "rate_limit"
```

`retryable` 字段默认由 `_RETRYABLE` 集合决定（`rate_limit`、`model_unavailable`、`unknown`），调用方可据此决定是否重试。目前系统内部没有自动重试，该字段供外部调用方使用。它在调用方那一侧只有一个含义：**重发这个请求安全吗**。`model="auto"` 找不到能按当前参数执行的模型时报 `invalid_params`、`retryable=False`（附路由首选候选的 `supports()` 原因），而不是 `model_unavailable`：同样的请求重发永远不会成功；`model_unavailable` 只留给「该 task_type 没有任何启用的模型」。

### HTTP 超时：三种处境，三种答案

`_request()` 同时服务提交（POST）和轮询（GET），所以 `CFGPUClient._timeout_error()` 一个抛出点覆盖了三种语义完全不同的处境，`retryable` 必须按 **method × phase** 分流，而不是一律 `True`：

| 处境 | 上游收到了吗 | `retryable` | `outcome_unknown` |
|---|---|---|---|
| connect 阶段（DNS / TCP / TLS 未完成） | 明确没有 | `True` | — |
| request 阶段 + GET（轮询） | 无关，轮询幂等 | `True` | — |
| request 阶段 + POST（提交） | **不知道** | `False` | `True` |

第三种曾是全系统唯一一个「既不能说成功、也不能说没发生」的错误：`TaskManager.create()` 的 POST（同步 / 异步两条路）都在 `insert_task` **之前**，所以请求阶段超时意味着**没有 task_id、没有落库**，而上游可能已经受理并计费——同步模型（Seedream / 万相 2.7 图像）整个生成都在这个 POST 里，`http_timeout: 120` 是能被一次 4K 出图逼近的。此前这里写死 `retryable=True`，等于向 agent 断言「重发是安全的」，照做就是双份计费。

因此新增 `CFGPUError.outcome_unknown`，`to_tool_result_dict()` 只在为真时输出；`phase`（`connect` / `request`）也从 `original` 抬进了结果顶层——判断要不要重发的依据不该靠读散文。测试：`test_submit_timeout_is_not_retryable_and_says_the_outcome_is_unknown` / `test_poll_timeout_stays_retryable` / `test_connect_phase_timeout_is_retryable_even_on_a_submit`。

**这条已经收窄。** 行现在先于 POST 落库，所以「没有可对账的东西」不再成立：`TaskManager._record_submit_failure` 在提交路径上接住这类错误，按它**证明了什么**分流——上游明确拒收的（4xx / connect 阶段超时 / 内容审核）把行收敛成 `failed`，因为那既没执行也没计费，说成「可能已计费」是把可重试的事说死了；证明不了的（request 阶段超时、传输层错误、上游 5xx）把行收敛成 `failed`，`error_type` 改成 `submission_lost`（**可重试**），清掉 `outcome_unknown`，并在文案末尾补上下一步：结果没能取回、`task_status` 也查不到，请直接重新发起（`understand` 额外提示降低 `analysis_depth`、缩短视频或收窄问题）。

**为什么不再留在 `dispatching` 并指向 `task_status`（2026-09-29）。** 这次 POST 在本进程里已经结束，而它要带回的东西——同步模型的整个结果、异步模型的上游 task_id——只在那一个响应里，之后没有任何路径会再写这一行。`get_status` 对没有上游 id 的行不 re-poll，`wait()` 只重读行，于是 `task_status` 永远返回 `status: "dispatching"`，按结果契约读就是「还在跑，继续轮询」——一条死路（生产上 `understand_vision` 调 qwen3.8-max 分析视频 180s 超时后撞上）。当初不写 `failed` 是怕它被读成「可以安全重发」，但这个顾虑对调用方没有可执行的意义：这次请求的结果无论如何都拿不回来了，重发是拿到结果的唯一途径，提示「可能已计费」只会让 agent 卡住。所以 `submission_lost` 是 `retryable: true`，文案也不提计费。`error_type` 存在行 payload 的保留键 `_error_type` 里（`public_payload()` 剥掉），`task_failed_error` 优先用它，因此 `task_status` / `task_wait` / 重放同一 `request_id` 报出的都是同一个 `submission_lost`，而不是被读回成 `task_failed`。超时文案本身也只写事实和 agent 能做的一步：该调的配置项（`http_timeout` / `connect_timeout` 的完整路径）只进服务端 WARNING 日志和 `original["setting"]`，因为 agent 改不了 config.yaml。`CFGPUClient` 那一层仍然照旧置位——它只看得见传输事实，看不见有没有落库；两层的分工就是这条收窄的实现方式。`outcome_unknown` 剩下的适用面只有「落库本身失败」。

### 失效 / 无权限端点：快速失败（非重试）

上游对**已下线或无访问权限**的模型有时返回 `HTTP 200 + error body`（OpenAI 兼容结构），无法仅凭 status 判断。`CFGPUClient._request()` 因此在 `resp.ok` 之外，额外检查 `body["error"]` 是否为非空 dict，命中则同样走 `from_http_response`。

若不特判，这类错误会落到 `error_type=unknown`（属于 `_RETRYABLE`），导致调用方反复重试一个永远不会恢复的端点。`from_http_response` 通过 `_is_dead_endpoint(code, raw_msg)` 识别这种情况：

- body code 为 `model_not_found`，或
- 消息文本包含 `does not exist` / `do not have access` / `does not have access` / `no access to`（见 `_DEAD_ENDPOINT_PHRASES`）

命中后强制 `error_type = "model_unavailable"` 且 `retryable = False`（显式覆盖默认值——`model_unavailable` 默认在 `_RETRYABLE` 中，用于 router 的"换个模型重试"语义）。

### card.md 提示机制

当错误属于 `invalid_params`、`model_unavailable` 或 `content_blocked` 类型时，service 层（`image.py` / `video.py` / `audio.py` / `vision.py` / `task.py`）会把 `adapter.model_name` 写入 `CFGPUError.model_id`。`to_tool_result_dict()` 在 `message` 中追加「根据校验原因调整通用参数，或重新选择支持该任务的模型」；同时在 dict 中添加 `model_id`，方便可信调用方关联实际模型。它**不会**引导 LLM 去读 `get_model_card`：agent 应以 `list_model_profiles` 的 canonical task 选型，具体参数合法性仍由 MCP preflight / adapter 校验决定。**所有运行时错误文本都不点名查询类工具**（`get_model_card` / `list_models` / `list_model_profiles` / `list_voice_profiles`），只写数据：task ID、字段名、`task_type`。原因是工具是否暴露由 `disabled_tools` 决定（生产配置就禁用了 `get_model_card`），Mode B / CLI 的工具名也不同。`test_errors.py::test_runtime_messages_name_no_model_lookup_tool` 用 AST 扫描 adapters / router / errors / task_manager / service / client 里的字符串字面量（docstring 除外），守住这条规则。**agent 侧只见 `model_id`（全局唯一的 `model_name`），从不暴露 MCP 内部的 `adapter_id` / `cfgpu_model_id`**。其他错误类型（`auth`、`rate_limit`、`timeout` 等）不追加提示。

### 错误在各层的展示方式

| 层 | 展示方式 |
|----|---------|
| MCP tools（`tools/`） | 工具内部 try/except → 返回 `{"error": True, "error_type": ..., "message": ..., "retryable": ..., "model_id": ...}` dict，LLM 可直接读取 |
| agent/dispatcher | `dispatch_tool()` 内部 try/except → 返回同上 error dict（`ValueError` 除外，编程错误继续上抛）|
| CLI | `print_error()` 打印到 stderr，`sys.exit(1)` |

**为什么 MCP tools 不依赖 FastMCP 的异常捕获？**  
FastMCP 捕获异常后设置 `isError: true`，但 MCP 客户端是否将其内容暴露给 LLM 取决于具体实现，行为不一致。主动返回 error dict 可确保错误消息始终出现在 tool result 内容中，LLM 一定能看到并推理。

`tool_error_dict(e)` 定义在 `errors.py`，`tools/` 层和 `dispatcher.py` 均通过 import 共用它。

**pydantic 校验错误只留「字段路径: 原因」**（`errors.format_validation_error`）。`str(ValidationError)` 会给每条附上
`[type=…, input_value=…, input_type=…]` 和 `For further information visit https://errors.pydantic.dev/…`：调用方通常是 LLM，
链接它打不开，`input_value` 则把它刚写的参数（有时是几 KB 的 prompt）原样回显，两者都只会被当成建议去「处理」。两处出口：
工具体内抛出的走 `tool_error_dict`（`error_type=invalid_params`）；FastMCP 在进入工具体**之前**做的入参校验（如 `RegionSpec`
的 validator）不经过它，由 `server._CfdreamMCP.call_tool` 截住 `ToolError`，按 `tool_error_result` 返回与工具体内完全相同的
错误信封（`content.error` + `invalid_params`、`isError=False`、`structuredContent.message_i18n`）——此前它是协议层 `isError`
纯文本，没有 `error_type`，也没有给人看的译文（2026-11-30 起改变）。
`validate_only` 预检与真实调用走同一条路径。测试：`tests/unit/test_validation_error_message.py`。

**本地参数报错的人读文案**（`local_errors.py`，2026-11-30）。还没发往上游、由本服务自己拒绝的参数错误有两个读者：
`content.message` 给 agent，写明参数和补救（`corrected_args`、句柄、换模型），保持不变；`structuredContent.message_i18n`
（`{zh, en}`）给人，**只描述问题**，不含任何写给 agent 的补救话术。它不像上游报错那样事后按正则匹配
（`error_normalization`），而是在抛出处声明 `code` + 参数、按目录渲染，所以改 agent 文案不会丢翻译。三种载体同一个
`Issue`：`supports()` 返回的 `Reason`（`str` 子类，即 agent 文案本身）、schema 校验器抛的 `LocalValueError`
（pydantic 把它留在 `ctx["error"]`）、router / 预检处设置的 `CFGPUError.issues`。pydantic 内置错误（缺参数、枚举、
越界、类型）按 `type` 通用渲染。尚未编码的 adapter 专属 `supports()` 拒绝在 router / 预检处退化为
`model_rejects_params`（「模型 X 不支持当前的参数组合」）：含糊，但绝不把 agent 话术给人看。`tool_error_result` 先用
`issues`，没有时才走上游翻译表。测试：`tests/unit/test_local_errors.py`（目录中英占位符一致、不含 agent 机制词）。

### 工具结果的 artifact 标记

MCP 工具（Mode A）在成功返回包含已生成媒体的结果时，会在结果顶层追加 `"artifact": True`，与 error dict 的 `"error": True` 顶层布尔标记对称，供 MCP 客户端快速判断"本次结果含可渲染产物"。

`task_status` / `task_wait` 的返回结构与 `generate_*` 对齐：`service/task.py` 的 `_present(task)` 在任务成功且**有产物**（非空 `urls` 或非空 `inline_media`，与 `annotate_artifact()` / `TaskManager.poll()` 的成功判据一致）时直接返回扁平的 `NormalizedResult` dict（顶层 `urls` / `expires_at` / 元数据），与 `generate_*` 完全一致；未完成时返回 `{task_id, status}` 信封（`tool_registry.pending_result()`，对应 generate 的 `wait=False`）。因此不再出现 `result` 嵌套层。**失败任务**由 `_raise_if_failed(task)` 抛出标准 `CFGPUError(task_failed)`（带 `model_id`——由 `registry.get(task.adapter_id).model_name` 映射得到，不暴露内部 `adapter_id`），经工具层 `tool_error_dict` 转成与 `task_wait` / `generate_*` 完全一致的 error dict——`task_status` 不再有独有的 `{status: "failed", error: "<string>"}` 信封。`wait_for_task()` 重建用于超时估算的最小 `req` 时也按 `adapter.task_type` 完整映射到对应 Input 类型（image/video/audio/understand），避免把错误的 Input 喂给 per-type 的 `estimate_poll_timeout()` 覆盖。

**`payload` 字段（真实 API 请求体回传）**：所有成功结果（`generate_*` 以及 `_present` 的成功分支）在 `NormalizedResult` 元数据之外追加 `payload` 字段，内容是 `Task.public_payload()` —— 即真正 POST 给该模型专属 API 的请求体（`adapter.build_payload(req)` 的产物，含 `cfgpu_model_id` 与各模型私有字段），而非通用工具入参。`public_payload()` 会剥除内部回显用的保留键 `_requested_aspect_ratio`（见 §异步 aspect_ratio 兜底），保证只暴露真实发往上游的字段。**该字段始终返回，不受 `return_metadata` 影响**：`return_metadata=False` 的精简输出（`urls` / `expires_at`）同样带上 `payload`。

**`request_id`（调用方关联标识回显 + 任务主键）**：`generate_*` 接受一个可选的 `request_id`，由调用方在**发起时**自选，用来把稍后经 `task_status` / `task_wait` 返回的异步 artifact / 失败 join 回原始的 generate 请求——异步流程里两者分属不同 tool_call，而 `task_id` 要等 POST 返回才有、同步模型更无 `task_id`，因此不能充当发起即得的关联键。

**它同时就是任务的主键**（见 §「Task 存储」）。正因为它在调用发出前就已知，它是唯一一个**响应丢失也不会跟着丢**的句柄：一次 `generate_*` 没有返回结果（超时 / 断连 / 服务重启）时，把同一个 `request_id` 传给 `task_status` 就能查到它的最终状态，不必也不该先重发。反过来，同一个 `request_id` 再次提交会**命中主键冲突**，本服务返回既有行、不再 POST——非终态就是「上次还在跑」，终态就是「上次已经跑完，拿既有产物」。这关掉了 checkpoint 重放导致的二次计费，前提是调用方那侧的 `request_id` 是**持久化**的（每次重放现算一个新值，这条会静默失效，症状是双倍计费而没有任何报错）。它只覆盖「同一次调用被重复投递」，不覆盖模型自己决定重来——那是一次新的工具调用，会带一个新的 `request_id`。实现复用 payload 保留键机制：`TaskManager.create()`（同步与异步两条路）经 `_stash_internal()` 把 `req.request_id` 存进 `_request_id` 保留键，`public_payload()` 与 `_requested_aspect_ratio` 一并剥除，故绝不上行到上游 API。回显在 **service 层**完成（`tool_registry.stamp_echo()`），而非 MCP wrapper——因此 MCP（Mode A）、Agent dispatcher（Mode B）、CLI（Mode C）三种直连 service 的模式一致生效；`_present()` 从 `task.payload` 取回并盖章成功/pending 两种形状，`CFGPUError.request_id` 则让失败结果（`to_tool_result_dict`）也带上它。一律"有值才加"（`setdefault`），不传时结果结构不变。`understand_vision` 恒同步、单次返回、无关联缺口，故不设此参数。

**`caption`（产物标签回显）**：与 `request_id` 同机制的第二个回显字段（同一个 `stamp_echo()`、同一套 `_stash_internal()` / `public_payload()` 保留键，键名 `_caption`），但用途不同——它是给**产物**起的一句人类可读短标签，服务端只存不解释。存在的理由是自建素材台账的客户端（DeerFlow / cf-dream 把每个生成产物登记为可用短 id 引用的 material）：标签若不能在发起时携带，台账条目就是无名的，只能事后再花一次工具调用补名字；而把它存进任务记录，正是**两段式**（`wait=False` → `task_wait`，产物晚一次 tool_call 才存在）无需客户端自持 `task_id → 标签` 映射的原因。两处刻意的取舍：①超长**截断不报错**（`CAPTION_MAX_CHARS=200`，`CaptionStr` 的 `AfterValidator`）——标签不影响出图，为它失败一整次调用不划算；②**失败路径不回显**——`CFGPUError` 带 `request_id` 不带 `caption`，调用失败即无产物可标注（由 `test_failed_task_carries_request_id_but_not_caption` 钉住）。三个 generate 工具的字段声明共用 `caption_field()`，避免三份副本漂移。

**`label`（产物名字回显）**：第三个回显字段，机制与 `caption` 逐字节相同（同一个 `stamp_echo()`、保留键 `_label`、共用的 `label_field()`），区别只在它是给**人**看的展示名 / 文件名。**为什么不与 caption 合并成一个字段**：两者服务的读者不同——caption 落在 agent 每轮重读的台账里，职责是让模型分辨哪条素材是哪条，因而要能消歧；label 落在用户的素材面板里当文件名，因而要短、要稳、不含文件系统拒收的字符。长到能消歧的描述做文件名很糟，短到能显示的文件名消不了歧。更硬的一条是**归属不同**：宿主通常允许 agent 随时改写 caption，而 label 是素材的出生名——合并即意味着一次无关的模型调用能改掉用户面板里的文件名。两处取舍：①`LABEL_MAX_CHARS=100`，比 caption 短是故意的（这是文件名），且只做**纯截断**——非法字符替换、后缀保留这类清洗留给宿主，只有它知道自己的存储规则；②**两个字段互不兜底**，只传一个绝不派生另一个，回落策略（label → caption → object_key 基名）属于宿主。`public_payload()` 现在剥的是 `_ECHO_PAYLOAD_KEYS` 这一个元组而非手写清单——会增长的正是这份清单，漏一个就是内部键静默泄进所有调用方看到的 payload。

**`inline_media`（无 URL 的内联产物）**：部分模型不给下载链接，直接把媒体内容返回 —— 目前只有 MiniMax 语音（十六进制字符串在 `output.data.audio`，`MiniMaxSpeechAdapter` 解码后转 base64 存进 `NormalizedResult.inline_media`，每项 `{data, mime_type, filename}`）。对这类模型 **`inline_media` 就是产物本身**，因此凡是判断"有没有产物"的地方都必须是 `urls` **或** `inline_media`：`annotate_artifact()`（打 `artifact` 标记）、`TaskManager.create()` / `poll()` 的"成功但无产物 → 失败"守卫、`_present()`（`task_status` / `task_wait` 的成功分支）、`tool_registry.lean_result()`（`return_metadata=False` 的精简输出，三个 generate service 共用同一个 helper，避免各写一份而漂移）。同步 guard 只适用于 `image` / `video` / `audio`，文本型 `understand` 明确豁免。MiniMax 还会检查 HTTP 200 内的 `output.base_resp.status_code`，例如 `2054 / voice id not exist` 会直接返回 `invalid_params`，而不是落成空成功结果。`return_metadata` 屏蔽的是**元数据**（`task_id` / `model_used` / `aspect_ratio` / `seed` / `usage`），从不屏蔽产物 —— 少了这条，MiniMax 的精简结果就是一个 `urls: []` 的空壳。同步模型也会经由 `generate_audio(wait=False)` → `task_status` 走到 `_present()`，故那一处同样必须认 `inline_media`。MCP 工具层则把它划入 `structured_keys`（`generate_audio` 与 `tools/tasks.py` 的两个工具都是），base64 数据只进 `structuredContent`，绝不进模型上下文。测试见 `tests/unit/test_inline_media_result.py`。

**系统音色目录（`voices.yaml`）**：每个 TTS 模型的可选音色存在 `models/<adapter_id>/voices.yaml`，schema 在 `voice_catalog.py`，语言代码表在 `capabilities/voice_languages.yaml`。它同时是 `list_voice_profiles` 的数据源和 `audio_tts.py` 本地 voice 校验的数据源 —— 一份列表，所以工具列出的音色必定能通过校验（`test_tts_validation_accepts_exactly_the_listed_voices`）。没有自己 `voices.yaml` 的模型沿 `adapter.yaml` 的 `extends` 链继承（MiniMax Turbo 读 HD 的），整份替换、不做逐条合并；查找走原始 YAML 而非 registry，父模型被 `disabled_models` 禁用时子模型仍能找到。

之前这两处都在运行时解析 `card.md` 的表格，再用正则从供应商措辞里猜性别、用子串匹配语言：MiniMax 两百多个外语音色叫 `Lady` / `Queen` / `Woman`，id 里没有 `female`，性别筛选几乎全漏；卡片写 `英文` / `美式英语`，于是 `language="English"` 一条都没有。现在性别和语言都是显式字段：`gender` 取 `male` / `female` / `neutral`（非人声）/ `unknown`，`unknown` 是"还没人听过"的显式状态 —— 照常列出，但不进入任何性别筛选，因为放到哪一边都是把猜测当事实；`languages` 是代码表里的代码，调用方的任意写法（`English` / `英文` / `英语` / `en`）经别名解析到同一个代码，按子标签前缀匹配（`en` 覆盖 `en-US`，`zh` 覆盖 `zh-sichuan`，粤语是独立的 `yue`）。`voice` 字段从不 strip 或规范化，理由同 2054 的 remedy。

**数据来源是平台的 `model_audio_voices` 导出，`voices.yaml` 是生成物，不手改。** `scripts/migrate_voice_catalogs.py EXPORT.json --force` 重新生成（`--check` 校验全部 `voices.yaml`），厂商映射为 `minimax → minimax-speech-2-8-hd`、`volcengine → seed-tts-2-0`，只收 `is_delete=0`、`is_custom=0` 的系统音色，按导出的 `sort` 排序。性别、年龄段（`age`：`child` / `young` / `middle_aged` / `senior`）、描述都直接取导出，不再从名字推断 —— 曾经试过按名字猜，24 条里错了 4 条（`Portuguese_Rudolph` 是女声）。语言由导出的 `language` 加上口音或变体标签细化成子标签（`英语` + `英语-美音` → `en-US`，`葡萄牙语` + `巴西葡萄牙语` 标签 → `pt-BR`），其余口音（`中国台湾口音` 等）留作 `accent` 展示文本；标签只保留风格特质（取自名字的 ` - ` 之后）和场景，重复字段内容的、平台"同款"、`通用场景` 都丢弃。重新生成前脚本会列出新增和删除的音色 id —— 被删的 id 从此过不了 `generate_audio` 的本地校验，值得看一眼；同一厂商下同名同语言的多个 id 会标 `# NOTE`（导出里 `zh_male_sophie` / `zh_female_sophie` 就是一例）。

本地校验接受"目录 ∪ 适配器 `_DEFAULT_VOICE`"：适配器在省略 `voice` 时本来就发送默认音色，而导出未必收录它（MiniMax 的 `male-qn-qingse` 就不在），显式写出默认音色却被拒绝，会让同一请求因为写法不同而成败不同。卡片里的音色表已删除，改为指向 `list_voice_profiles`，免得 `get_model_card` 展示一份会过时的副本（`test_cards_point_to_the_catalog_instead_of_listing_voices`）。

`tool_registry.annotate_artifact(result)` 是单一实现：当 `result` 含非空 `urls` 或非空 `inline_media`（顶层；并保留对嵌套结果的兼容判断作兜底，两个分支的判据一致，都认 `urls` 或 `inline_media`）时打标记；无产物的结果（`wait=False` 的 pending、轮询中的 running、error dict）原样返回。`tools/generate.py`、`tools/tasks.py` 在各工具 `return` 处包一层调用。该标记只在 MCP 工具层加，service / dispatcher / CLI 的原始返回不受影响。

### 统一的结果契约：`error` / `artifact` / `status`

`generate_*`、`task_status`、`task_wait` 三类工具返回**同一套形状**，调用方按固定顺序判断 `error` → `artifact` → `status` 即可回答「这个请求结束了没有」：

| 形状 | 判据 | 含义 |
|---|---|---|
| 终态·成功 | `artifact: true` | `urls` / `inline_media` + 元数据 + `payload` |
| 未终态 | 无 `error`、无 `artifact` | `{task_id, status}`（+ 可选 `last_error`） |
| 终态·失败 | `error: true` | `error_type` / `message` / `retryable`（+ `model_id` / `task_id` / `phase` / `outcome_unknown`） |

**失败仍然走 error 而不是 `status: "failed"`**，是刻意的：`_raise_if_failed` 存在的理由就是让三类工具的失败形状一致，而 `error_type` / `retryable` / `card_hint` 才是携带补救措施的地方——换成一个枚举值等于把一整套可执行的诊断降级成一个词。于是 `status` 的取值实际只用到 `succeeded` / `running` / `pending`，`failed` 是个空成员，调用方不必等它。

**异步失败的错误类型由 adapter 决定，且只在一处构建。** 同一个失败行会经由 `task_status`、`task_wait`、`generate_*(wait=True)` 和重放同一 request_id（`_existing`）四条路径报告，四处原本各自 `raise CFGPUError("task_failed", task.error)`；现在统一走 `task_manager.task_failed_error()`，它调用 `ModelAdapter.translate_task_failure(error)`，adapter 可返回 `(error_type, user_message, card_hint)` 改写默认的 `task_failed`。只建一处，是为了让改写不会只覆盖其中一部分路径。库里存的 `error` 列保持上游原文，改写只发生在报告时；`user_message` 必须以上游原文开头，便于和供应商日志对账。为了让 adapter 有稳定的键可匹配，`_extract_error_message` 现在对 `error: {code, message}` 形态保留符号化的 code（`CODE: message`，与 DashScope 的 `output.code` 同一做法；message 已含 code 时不重复）——这也改变了 MiniMax H3 等同形态上游的失败文本，前面多了 code。首个使用者是 Seedance 2.5：`InvalidParameter.TaskTypeConstraint`（`auto` 下被判为编辑/延长但 ratio/duration 不兼容）与 `InvalidParameter.TaskTypeMismatch`（声明的子任务与提示词意图不符）改判为 `invalid_params`，并附上具体的参数修改建议（CFGPU 中转实测会去掉 code，只留 Ark 的英文原文，所以 Constraint 也按原文里的 `identified your task as` 匹配，排在 code 匹配之后）；两者都是请求本身导致的，原样重试永远不会成功。card 已写明子任务约束表，所以保留 `card_hint`。测试见 `tests/unit/test_seedance_task_failures.py`。

**`status` 是机器枚举，不再兼放散文。** `annotate_artifact()` 此前把 `"Success. URLs already generated; …"` 直接写进 `status`，于是同一个键上同时住着 `"running"` 和一句英文——最自然的写法 `status == "succeeded"` 永远为假，而唯一能用的写法是解析散文做控制流；更糟的是调用方必须**先知道自己拿到的是哪种形状**，才能正确读那个本该用来判断形状的键。现在 `status` 只放枚举（`TASK_STATUS_VALUES`），散文挪到 `note`。

那句散文有真实职责，不能删：宿主若把 `urls` 从 LLM 可见的 content 里改写掉（DeerFlow 的 MaterialsMiddleware），模型就失去了「生成已完成」的**内容内**证据，会对一个已经出图的任务继续轮询。它顺带修掉一个隐患——`"Partial success."` 过去是 `status` 的**取值**，很容易被读成第三种状态而继续轮询，而它其实是终态（那句话自己写着「重跑是拿到它们的唯一办法」）；现在拆成 `status: "succeeded"` + 非空 `partial_errors`，状态与瑕疵各归各位。

**「成功但无产物」在展示层也收敛成失败。** `_raise_if_failed` 除了 `status == "failed"`，还把「`succeeded` 且既无 `urls` 也无 `inline_media`」当作失败呈现（只读视图，不回写数据库，讨论留痕）。理由是 `get_status` 刻意**不**重查终态行（那是脏数据，不是在途工作），于是这种行过去会落进未终态信封并带着 `status: "succeeded"` —— 按上表的判据读就是「还没完，继续轮询」，而它永远不会变。当前代码写不出这种行（`create()` 与 `poll()` 在写入时就已转成 `failed`），但早于那两道守卫的历史行正是会变成死循环的那一种。

**唯一的例外是 `validate_only` 预检**：它返回 `{validated, model_used, …}`，三个键一个都没有（`annotate_artifact` 也刻意不给它盖章），入口判据是 `validated in result`。`understand_vision` 也不在这套契约里——产物是文本，无 `artifact` 标记、无 `task_id`、恒同步，终态判据只有「没有 `error`」。

测试：`tests/unit/test_result_contract.py`。

---

## 8. 文件结构速查

```
src/cfgpu_mcp/
│
├── server.py                   Mode A 入口，注册工具，按 settings.transport 启动 stdio / streamable-http
├── settings.py                 config.yaml 加载（env override）→ Settings
├── context.py                  请求级 token ContextVar（streamable-http 多租户）
├── http_app.py                 RequestContextMiddleware（token + 清理）+ build_http_app()
├── config.py                   单例资源管理（settings / registry / 按 provider 的 client / task_repository）
├── tool_registry.py            Pydantic 输入模型 + get_anthropic_tools() + NormalizedResult
├── router.py                   model="auto" 评分选模型
├── task_manager.py             同步/异步任务创建、轮询、等待
├── errors.py                   CFGPUError，HTTP 状态 → error_type 映射
│
├── adapters/
│   ├── base.py                 ModelAdapter ABC + @register_python_adapter + PollConfig
│   ├── registry.py             YAML 加载、extends 合并、Python 类解析
│   ├── generic.py              YAML DSL 驱动的通用 adapter
│   ├── seedance_video.py       Seedance 系列 Python Adapter（WAN 2.0 / WAN 2.0 Fast / Seedance 2.0 / 2.0 Fast / 1.5 Pro 共用）
│   ├── seedream.py             Seedream 系列 Python Adapter（同步模型；5.0 lite / 5.0 Pro / 4.5 / 4.0 共用。Pro 为单图模型并静默忽略 n>1；所有档位均映射为精确像素，不上行档位名）
│   ├── async_image.py          _AsyncImageBase + GptImage2 / NanoBanana Adapter
│   ├── happyhorse_video.py     HappyHorse 的 Python Adapter（DashScope 风格）
│   ├── kling_video.py          Kling Video O1 的 Python Adapter（flat prompt/size/mode/seconds/sound + image_list/video_list）；validation_corrections 把 with_audio 钉进 corrected_args
│   ├── wan_video.py            万相 2.6/2.7 视频家族 Adapter（HappyHorse 风格请求 + Seedance 标准轮询；_build_input 钩子区分 2.6 扁平字段 / 2.7 media 数组）
│   ├── grok_video.py           Grok Imagine Video 1.5 的 Python Adapter（扁平 video_length/resolution_name/refer_images + data 包裹的轮询响应）
│   ├── audio_tts.py            语音合成（task_type=audio）：SeedTTSAdapter（豆包 seed-tts，异步）+ MiniMaxSpeechAdapter（MiniMax speech，同步）
│   ├── vision_chat.py          视觉理解（task_type=understand）：QwenVisionAdapter（Qwen3-VL，OpenAI 兼容 chat/completions，同步，返回文本）
│   ├── cfdream_h3.py           MiniMax H3（provider: comfy，自建 comfy-gateway）：t2v/i2v/flf2v 与 r2v 两套权重各一个类，互斥的素材槽位在 supports() 里判，使 auto 能在两者间路由
│   ├── minimax_h3.py           MiniMax-H3（provider: cfgpu）：MiniMax 视频 V2 的扁平 content[] + role 形状，走 CFGPU 统一视频路由；创建平铺 / 查询套 task，_task() 对两种都成立；id 键名同理三种拼法一起读（`task_id` / CFGPU 实际应答的 `taskId` / 信封内的 `id`，见 _TASK_ID_KEYS）
│   └── __init__.py             导入 seedance_video、seedream、async_image、happyhorse_video、kling_video、wan_video、grok_video、audio_tts、vision_chat、cfdream_h3、minimax_h3 触发注册
│
├── capabilities/
│   └── media_tasks.yaml        唯一的任务词典（task_catalog.py 加载校验）；不含 API 参数规则
│
├── models/
│   ├── wan-2-0/
│   │   ├── adapter.yaml        完整配置（含 tasks: 与 inputs:）
│   │   └── card.md             模型说明
│   ├── wan-2-0-fast/
│   │   ├── adapter.yaml        只写差异，extends: wan-2-0
│   │   └── card.md
│   ├── doubao-seedance-1-5-pro/
│   │   ├── adapter.yaml        extends: wan-2-0, card_base: ~（不继承 card.md）
│   │   └── card.md
│   ├── doubao-seedance-2-0/
│   │   ├── adapter.yaml        Seedance 2.0，API 等同 WAN 2.0，extends: wan-2-0, card_base: ~
│   │   └── card.md
│   ├── doubao-seedance-2-0-fast/
│   │   ├── adapter.yaml        extends: doubao-seedance-2-0, card_base: ~
│   │   └── card.md
│   ├── doubao-seedance-2-0-mini/
│   │   ├── adapter.yaml        extends: doubao-seedance-2-0, card_base: ~（高性价比）
│   │   └── card.md
│   ├── doubao-seedance-2-5/
│   │   ├── adapter.yaml        extends: doubao-seedance-2-0, card_base: ~（30s、50 参考素材、max_duration_seconds: 30）
│   │   └── card.md
│   ├── doubao-seedream-5-0-lite/
│   │   ├── adapter.yaml
│   │   └── card.md
│   ├── doubao-seedream-5-0-pro/
│   │   ├── adapter.yaml        extends: doubao-seedream-5-0-lite, card_base: ~（单图、1K/2K，不支持组图/联网搜索）
│   │   └── card.md
│   ├── doubao-seedream-5-0-flash/
│   │   ├── adapter.yaml        extends: doubao-seedream-5-0-pro（同步单图、1K/1.5K/2K、低成本高速）
│   │   └── card.md
│   ├── doubao-seedream-4-5/
│   │   ├── adapter.yaml        extends: doubao-seedream-5-0-lite, card_base: ~
│   │   └── card.md
│   └── doubao-seedream-4-0/
│       ├── adapter.yaml        extends: doubao-seedream-5-0-lite, card_base: ~
│       └── card.md
│   ├── happyhorse-1-0-t2v/
│   │   ├── adapter.yaml        DashScope 风格异步视频模型
│   │   └── card.md
│   ├── happyhorse-1-0-r2v/
│   │   ├── adapter.yaml        参考生视频，extends: happyhorse-1-0-t2v, card_base: ~
│   │   └── card.md
│   ├── happyhorse-1-0-video-edit/
│   │   ├── adapter.yaml        视频编辑（源视频+参考图），extends: happyhorse-1-0-t2v, card_base: ~
│   │   └── card.md
│   ├── kling-video-o1/
│   │   ├── adapter.yaml        可灵 O1，flat payload，目前仅 text_to_video
│   │   └── card.md
│   ├── kling-v3-omni/
│   │   ├── adapter.yaml        可灵 V3 全能版，extends: kling-video-o1, card_base: ~
│   │   └── card.md
│   ├── wan-2-7-image/
│   │   ├── adapter.yaml        万相 2.7 图像，WanImageAdapter（同步图像；region_edit 走 bbox_list）
│   │   └── card.md
│   ├── wan-2-7-i2v/
│   │   ├── adapter.yaml        万相 2.7 图生视频，独立 WanVideoAdapter（仅 image_to_video）
│   │   └── card.md
│   ├── wan-2-7-r2v/
│   │   ├── adapter.yaml        万相 2.7 参考生视频，WanVideoR2VAdapter（reference_to_video）
│   │   └── card.md
│   ├── wan-2-7-t2v/
│   │   ├── adapter.yaml        万相 2.7 文生视频，WanVideoT2VAdapter（text_to_video；可选驱动音频走扁平 input.audio_url，无 media）
│   │   └── card.md
│   ├── wan-2-7-videoedit/
│   │   ├── adapter.yaml        万相 2.7 视频编辑，WanVideoEditAdapter（video_edit，源视频+参考图）
│   │   └── card.md
│   ├── wan-2-6-t2v/
│   │   ├── adapter.yaml        万相 2.6 文生视频，Wan26VideoT2VAdapter（扁平 input）
│   │   └── card.md
│   ├── wan-2-6-i2v/
│   │   ├── adapter.yaml        万相 2.6 图生视频，Wan26VideoI2VAdapter（img_url + 可选 audio_url）
│   │   └── card.md
│   ├── wan-2-6-r2v/
│   │   ├── adapter.yaml        万相 2.6 参考生视频，Wan26VideoR2VAdapter（reference_urls 扁平列表）
│   │   └── card.md
│   ├── cfdream-minimax-h3/
│   │   ├── adapter.yaml        MiniMax H3（provider: comfy）t2v/i2v/flf2v，仅 480p（标定状态，非能力上限）
│   │   └── card.md
│   ├── cfdream-minimax-h3-r2v/
│   │   ├── adapter.yaml        MiniMax H3 参考素材生视频，extends: cfdream-minimax-h3, card_base: ~（另一套权重，不与上者混用）
│   │   └── card.md
│   ├── cfgpu-minimax-h3/
│   │   ├── adapter.yaml        MiniMax-H3（provider: cfgpu，内建；逐请求令牌对它生效），resolutions: [480p, 768p, 2k] + default_resolution: 768p，4–15s
│   │   ├── card.md
│   │   └── reference           MiniMax 视频 V2 上游 API 文档
│   ├── cfgpu-minimax-turbo-h3/
│   │   ├── adapter.yaml        MiniMax H3 Turbo（降级版 H3，公开 id 与 CFGPU id 均为 minimax-turbo-h3），extends: cfgpu-minimax-h3；仅 resolutions 不同：[480p, 768p]；default_for: []
│   │   └── card.md
│   ├── grok-imagine-video-1-5/
│   │   ├── adapter.yaml        Grok Imagine Video 1.5，GrokVideoAdapter（公开 id cf-imagine-video-1.5）
│   │   └── card.md
│   ├── grok-imagine-video/
│   │   ├── adapter.yaml        Grok Imagine Video，extends: grok-imagine-video-1-5, card_base: ~（更便宜，公开 id cf-imagine-video）
│   │   └── card.md
│   ├── seed-tts-2-0/
│   │   ├── adapter.yaml        豆包语音合成 2.0（task_type=audio，异步，SeedTTSAdapter）
│   │   └── card.md
│   ├── minimax-speech-2-8-hd/
│   │   ├── adapter.yaml        MiniMax 语音 2.8 HD（task_type=audio，同步，MiniMaxSpeechAdapter）
│   │   └── card.md
│   ├── minimax-speech-2-8-turbo/
│   │   ├── adapter.yaml        extends: minimax-speech-2-8-hd（更快更省）
│   │   └── card.md
│   ├── qwen-3-6-plus/
│   │   ├── adapter.yaml        Qwen3.6-Plus（task_type=understand，同步，QwenVisionAdapter）
│   │   └── card.md
│   ├── gpt-image-2/
│   │   ├── adapter.yaml
│   │   └── card.md
│   ├── nano-banana-2/
│   │   ├── adapter.yaml
│   │   └── card.md
│   ├── nano-banana-pro/
│   │   ├── adapter.yaml        extends: nano-banana-2
│   │   └── card.md
│
├── service/                    业务逻辑层（三种模式共享）
│   ├── image.py                generate_image()
│   ├── video.py                generate_video()
│   ├── audio.py                generate_audio()（语音合成 / TTS）
│   ├── vision.py               understand_vision()（视觉理解 / 图像推理 / 视频理解，返回文本）
│   ├── task.py                 get_status() / wait_for_task()
│   └── model.py                list_model_profiles() / list_models() / get_model_card()
│
├── tools/                      Mode A：FastMCP 工具注册（参数重声明层）
│   ├── generate.py
│   ├── understand.py           understand_vision 工具
│   ├── tasks.py
│   └── models.py
│
├── agent/                      Mode B：SDK 直接访问接口
│   ├── dispatcher.py           Anthropic SDK dispatch_tool()
│   ├── openai_tools.py         get_openai_tools() + openai_dispatch_tool()
│   └── langgraph_tools.py      get_langgraph_tools() → StructuredTool 列表
│
├── cli/                        Mode C：命令行入口
│   ├── main.py                 click 根命令组
│   ├── cmd_generate.py         cfgpu generate image/video/audio
│   ├── cmd_understand.py       cfgpu understand（视觉理解，文本输出 stdout）
│   ├── cmd_task.py             cfgpu task status/wait
│   ├── cmd_models.py           cfgpu models list/card
│   └── output.py               print_result() / run_with_progress() / print_error()
│
└── client/
    ├── cfgpu_client.py         aiohttp HTTP 客户端（最底层）；token 逐请求注入；CFGPU_DRY_RUN=1 时记录请求日志不发送
    ├── repository.py           TaskRepository 接口 + SqliteTaskRepository + create_task_repository() 工厂
    ├── postgres_repo.py        PostgresTaskRepository（asyncpg 连接池，[postgres] 可选依赖）
    └── db.py                   SQLite CRUD（insert/update/get/list）+ open_db(path)
```

> 项目根另有 `config.example.yaml`（配置模板，运行时 `config.yaml` 被 gitignore）。streamable-http 多租户/扩展设计详见 `docs/streamable/http-mcp-servers.md`。

---

## 9. 常见开发任务

### 添加新模型（仅配置差异）

适用场景：新模型和已有模型 payload 结构相同，只有 `cfgpu_model_id`、速度、费用不同。

```bash
mkdir src/cfgpu_mcp/models/wan-2-0-turbo
```

`adapter.yaml`:
```yaml
extends: wan-2-0
adapter_id: wan-2-0-turbo
display_name: "WAN 2.0 Turbo"
cfgpu_model_id: wan-video-turbo
model_name: wan-video-turbo   # 唯一对外暴露的标识，通常与 cfgpu_model_id 同名即可
cost_tier: 4
speed_tier: 5
poll_config:
  default_timeout: 200
```

`card.md`（可选，只写差异，空文件也可以）

无需写 Python 代码。重启后自动加载，`wan-2-0-turbo` 会复用 `SeedanceVideoAdapter`。

---

### 添加新模型（需要自定义 payload 逻辑）

1. 创建目录和 YAML（同上，可不写 `extends`）
2. 创建 Python Adapter：

```python
# src/cfgpu_mcp/adapters/my_model.py
from cfgpu_mcp.adapters.base import ModelAdapter, register_python_adapter
from cfgpu_mcp.tool_registry import GenerateImageInput, NormalizedResult

@register_python_adapter
class MyModelAdapter(ModelAdapter):
    adapter_id = "my-model"   # 必须和 adapter.yaml 中的 adapter_id 一致

    def build_payload(self, req):
        assert isinstance(req, GenerateImageInput)
        return {
            "model": self.cfgpu_model_id,  # 只在这里用 cfgpu_model_id
            "prompt": req.prompt,
            # 自定义映射逻辑...
        }

    def parse_response(self, resp) -> NormalizedResult:
        return NormalizedResult(
            urls=[resp["result"]["url"]],
            expires_at=None,
            task_id=resp.get("id"),
            model_used=resp.get("model"),  # 可为 None；见下方兜底说明
            seed=None,
            usage=resp.get("usage"),  # 原样保留 API 的 usage 对象（计费结构因 API 而异）
        )
```

> **`model_used` 一律回填为 `model_name`**：adapter 的 `parse_response()` 常把 `resp.get("model")`（API 响应里回显的值，其实就是内部 `cfgpu_model_id`）写进 `model_used`，但这个值绝不能直接暴露给调用方。因此 `TaskManager` 在 `create()`（同步）和 `poll()`（异步）中，于 `parse_response()` **之后无条件覆盖**：`result.model_used = adapter.model_name`——不是"缺省才兜底"，而是每次都用公开标识覆盖掉 adapter 可能塞进来的内部 ID。这对 `model="auto"` 尤为关键——调用方唯一能得知 router 实际选中哪个模型的渠道就是 `model_used`，它必须是一个稳定、公开的 `model_name`。

> **`usage` 与计费口径**：`usage` 默认**原样透传**上游的 `usage` 对象（`resp.get("usage")`），因为各 API 的计费结构差异过大，归一化只会丢信息。按 token 计费的模型（Seedance / 万相 2.0 家族）读 `usage.totalTokens`；按秒计费的模型（万相 2.6 / 2.7、HappyHorse）读 `usage.duration` + `usage.sr`（分辨率短边），上游都已回传。
>
> **CF Image 2 / 2.5 Sunburst / 2.5 Flare**（`ImageGPTAdapter`）按 token 计费，但任务查询响应**没有顶层 `usage`**——用量在 `data.result.tokenUsage`（`{textInputTokens, imageInputTokens, imageOutputTokens, totalTokens}`，2026-10-15 对 gpt-image-2 与 gpt-image-2.5-flare 实测）。`parse_response` 先取顶层 `usage`，缺失时原样取 `tokenUsage`；此前只读顶层，三个模型的 `usage` 一直是 `null`。同基类的 Nano Banana 任务记录里没有任何用量字段（`task_type: nano_generation`，只有 `images` / `source_images` / `proxy_images`），所以只在 `ImageGPTAdapter` 上读 `tokenUsage`，Nano 的 `usage` 仍为 `null`。同一记录里的积分结算（`tokenBillingSettlement` / `data.token_billing_settlement`）不进 `usage`。
>
> 唯一的例外是**可灵**（`KlingVideoAdapter`）：它同样按秒 × 分辨率档位计费，但任务响应里**根本没有 `usage` 对象**——计费数值散落在顶层 `seconds`（字符串 `"5"`）与 `size`（`"1920x1080"`）中。因此 `_build_usage()` 把它们组装成与按秒计费同族一致的 `{duration, sr, ratio}`：`duration` 转为数字，缺失时（视频编辑任务时长跟随源视频，payload 不带 `seconds`）退回 `taskResult.videos[0].duration`；`sr` 取 `size` 的**短边**（档位按短边划分）；`ratio` 由 `_RATIO_BY_SIZE`（`_SIZE_MAP` 的反表）查得，未收录的 size 才退回 gcd 约分——直接 gcd 会把 `854x480` 算成 `427:240` 而非 `16:9`。三项全为 `None` 时返回 `None`，避免产出一条全空的计费记录。这也是可灵唯一能拿到解析后 `ratio` 的来源（响应只有像素 `size`），故 `aspect_ratio` 也复用它。

> **`aspect_ratio` 回传**：`aspect_ratio` 是回传给客户端的宽高比元数据，取值**优先用上游响应实际返回的 `ratio`**——部分 API（如 WAN，响应里带 `"ratio": "9:16"`）会回传解析后的真实宽高比，这在请求传 `adaptive` 时尤其有意义。各 adapter 的 `parse_response()` 在响应含 `ratio` 时即填入 `result.aspect_ratio`；仅当响应未回传时，才由 `TaskManager` 兜底为**请求**的 `aspect_ratio`（`if not result.aspect_ratio: ...`——这里是真正的"缺省才兜底"，与上面 `model_used` 的无条件覆盖不同）。
>
> 该请求兜底值并非来自响应，而异步模型的结果要到 `poll()` 才定型、此处已无请求对象，因此 `create()` 把请求的 `aspect_ratio` 暂存进**入库的** payload（保留键 `_requested_aspect_ratio`），`poll()` 再从 `task.payload` 取回。该保留键只进数据库、不会发往上游（POST 用的是干净的 payload），且 payload 仅供内部回读、从不重新提交，因此对上游与客户端均无影响，同时也让 `task_status` 重新轮询时仍能带上正确的宽高比。

3. 在 `adapters/__init__.py` 中导入（触发注册）：

```python
from cfgpu_mcp.adapters import seedance_video, seedream, my_model
```

---

### 添加新工具（新 service 函数）

以添加 `cancel_task` 为例：

**第一步**：在 `tool_registry.py` 新增 Pydantic 输入模型和 `_REGISTRY` 条目：

```python
class CancelTaskInput(BaseModel):
    """Cancel a pending or running task."""
    task_id: str = Field(description="Task ID to cancel")

_REGISTRY.append(("cancel_task", CancelTaskInput))
```

**第二步**：在 `service/task.py` 实现业务逻辑。

**第三步**：在 `agent/dispatcher.py` 的 `match` 分支中添加路由。

**第四步**：在 `tools/tasks.py` 的 `register()` 中添加 FastMCP 包装（Mode A）。

**第五步**：在 `cli/cmd_task.py` 中添加 CLI 命令（Mode C）。

`get_openai_tools()` 和 `get_langgraph_tools()` 会自动从 `_REGISTRY` 读取，无需修改。

---

### 模板库：新增或修改模板

模板库（`search_templates` / `get_template`）的内容不在代码里，在 git 目录 `templates/`：

1. 新记录写成 `templates/records/<kind>/<id>.v1.yaml`（schema 见 `template_library/schema.py`）；批量导入先用 `scripts/templates/import_sources.py` 写进 `templates/_staging/`，人工审过再移入 `records/`。
2. 运行 `python scripts/templates/build_bundle.py`：校验 schema、分类词表、正文无模型方言、`verified_on` 是真实模型、已发布版本未被改动，再编译 `template_library/templates.bundle.json`。
3. 已发布记录的正文不能原地修改：改正文就发新版本 `<id>.v2.yaml`；下架用 `status: withdrawn` + `withdrawn_reason`，不删文件。
4. 分类取值是封闭词表（`templates/catalog.yaml`）；新增取值要先加进词表，并避免与已有取值近义重复。
5. 封面用 `scripts/templates/import_covers.py <来源> <路径>` 写进 `templates/covers/<id>/<version>.jpg|webp` 并登记 `covers/credits.yaml`（需要项目环境外装有 Pillow 的 Python）。来源选项与 `import_sources.py` 对应（`gpt-image2` / `awesome-styles` / `minimax-h3` / `evolink`）；大批量导入用 `--max-edge 640 --quality 80` 控制仓库体积。

运行时只读内存索引，没有写接口，也不查数据库。设计见 `docs/template-library-and-dialect.md` §6。

---

### 修改工具参数

工具参数定义在**四处**，需同步修改：

1. `tool_registry.py` 中的 Pydantic 模型（Mode B + schema 生成的来源）
2. `tools/*.py` 中的函数签名（Mode A，FastMCP 限制）
3. `service/*.py` 中的函数签名（实际实现）
4. `cli/cmd_*.py` 中的 click options（Mode C）

若该参数还要进入 API 请求体，则需第 5 处：相关 adapter 的 `build_payload()`。

#### 通用参数 vs `model_specific`

跨多数模型、用户高频调整的开关应做成**通用参数**（typed field），而不是埋在 free-form 的 `model_specific` 里。已有两个范例：

- `with_audio`：视频音频开关，`SeedanceVideoAdapter` 映射为 `generate_audio`。
- `watermark`：水印开关，类型为 `bool`，**默认 `false`**。Agent / MCP / service 三层的默认值保持一致；即使 caller 未传值，支持水印字段的 adapter 也会显式写入上游 payload。不同 API 形状分开处理：`seedream`、`seedance_video` 和 `happyhorse` 使用顶层 `payload["watermark"]`，WAN 2.6/2.7 使用 `payload["parameters"]["watermark"]`。它们都在 `model_specific` 合并之前写入，因此显式的模型私有值仍可覆盖。`MiniMax-H3` 的该字段叫 `aigc_watermark`（AIGC 标识水印），同样每次显式写入。上游没有该请求字段的 adapter（GPT Image / Nano Banana、Grok、Kling、以及走 comfy-gateway 的 `cfdream/minimax-h3*`）继续忽略它，避免传入未知字段。
- `n`：图片数量参数（全局 1-15），默认 1。声明了 `multi_image_group` 能力的模型才认 `n>1`，且都是**上限**：`gpt-image-2` 接受 **1-10**，以顶层 `n` 原样下发；Seedream 系写成 `sequential_image_generation=auto` + `sequential_image_generation_options.max_images=n`；`wan2.7-image` 写成 `parameters.enable_sequential=true` + `parameters.n`（上限 12，超出由 `supports()` 在发请求前拒绝），**两个键永远一起下发**——只发 `enable_sequential` 时上游的 `n` 默认值是 12，那是 12 张的账单。模型可返回少于请求值的图片。不支持该能力的图像模型（包括 Seedream 5.0 Pro / Flash、nano-banana）静默忽略 `n`（2026-09-30 起 Pro / Flash 也不再报错——d8aaf37 曾给 Pro 单独加过 `n must be 1`，分层拆解也曾拒绝 `n>1`，两处都与这条规则矛盾，已删除），继续发送其他参数并生成单张图片。
- `resolution`（视频）：统一枚举是 `480p / 720p / 768p / 1080p / 2k / 4k`，**默认值是 `None`，不是某一档**。**分辨率是逐模型的取值集合**：能查到官方取值范围的模型在 `adapter.yaml` 用 `resolutions: [...]` 声明（Seedance 2.5 / 2.0 fast / 2.0 mini 均为 `[480p, 720p]`，Seedance 2.0 为 `[480p, 720p, 1080p, 4k]`，MiniMax-H3 为 `[480p, 768p, 2k]`），由 `ModelAdapter.supports()` 统一校验；未声明（`None`）= 不做本地限制，即该字段引入前的行为。否则上游会回 `the parameter resolution specified in the request is not valid for model X in i2v`。`1080p` 由 WAN 2.0 / Doubao Seedance 2.0 / Doubao Seedance 1.5 Pro / HappyHorse 支持（`happyhorse` 在 `build_payload` 中 `.upper()` 成 `1080P`；`happyhorse` 仍拒绝 `480p`）。**另一例外：WAN 2.0 Fast 文生视频（t2v）不支持 `1080p`，`supports()` 会拒绝（仅 480p/720p；带首帧/参考图视频的 i2v 场景才放行 1080p）；`model="auto"` 命中该组合时会自动回退到完整版 WAN 2.0。**

- `with_audio`：统一开关，但**只有四个族真的会发它** —— 可灵（`sound: on/off`）、Seedance（`generate_audio`）、`cfdream/minimax-h3*`（`with_audio`）；万相 2.6/2.7 与 HappyHorse 压根不发，Grok 与 `MiniMax-H3` 恒出音频、没有开关。**可灵额外把它钉进 `corrected_args`**（`KlingVideoAdapter.validation_corrections`，2026-09-07）：上游 `sound` 默认 `off`，而统一 Schema 的 `with_audio: bool = True` 总会发送，起决定作用的是一个与模型自身相反的默认值 —— 而它是静默的。按调用方原始参数生成的审批卡上没有音频这一行，人却批准了一条自带配乐的片子。所以这是**钉住（pin）而非回退**，与 `model="auto"` 解析后回钉具体模型同形、同理由：审批只有在指明「到底会跑什么」时才有意义。**无条件钉**，因为它必须无条件：`with_audio` 是带具体默认值的裸 `bool`，传了 `True` 的调用方和什么都没传的调用方到这里完全一样，「只在缺省时补」根本不可表达，而猜错的那一半恰恰是唯一需要补的那一半。范围也是刻意只给可灵的 —— Seedance 同样认这个字段，要不要一并钉是逐个 card 该做的判断，不是改一个 adapter 的副作用（`test_only_kling_pins_with_audio` 钉住这条边界）。`with_audio` 原样映射为 `sound`，**带参考视频时一律下发 `off`**（2026-10-22）：上游实测报 `sound must be off when video_list is provided`，V3 Omni reference 也写明「有参考视频时，sound 参数值只能为 off」。此前以「未经验证、价格表有『有视频输入的有声视频』一档」为由原样下发；那一档对应的应是 `keep_original_sound`。不在 `supports()` 拒绝 —— `with_audio` 默认 `true`，拒绝就会让每个不提声音的参考视频请求失败、并把可灵挤出 `auto` 的参考视频路由；改为 `KlingVideoAdapter._sound()` 一条规则同时决定下发值与 `corrected_args.with_audio`（`model_specific.sound` 仍优先）。`refer_type` / `keep_original_sound` 作为 `model_specific` 简写由 adapter 取出、写进每个 `video_list` 项，`_check_video_entry_fields` 本地校验取值、`base` 恰好一段视频、不与 `video_list` 整体覆盖并用。另一条独立于 `refer_type` 的规则在 `supports()`：有任何视频输入时，图片只能作参考图，`first_frame` / `last_frame` 被拒（拒绝理由给出改放 `reference_images` 的做法）—— 不悄悄改写成参考图，因为首帧锁定开场画面、参考图只影响观感，换掉它会产出一条看似合理、照样计费的错结果。参考视频 + 参考图不受影响。**`adaptive` 也钉**（2026-10-21）：可灵 `size` 只有 16:9 / 9:16 / 1:1，没有自适应取值，`adaptive` 一直按 16:9 下发却不出现在 `corrected_args` 里 —— 审批卡写着「adaptive」，竖屏源视频的编辑却回来一条横屏。Grok 同理。现在二者与万相 / HappyHorse 一样把替换值写进 `corrected_args`；`test_aspect_ratios.py::test_adaptive_is_sent_as_is_left_out_or_pinned_by_the_preflight` 对每个视频模型 × 素材形态要求：payload 里比例字段要么原样是 `adaptive`，要么缺席（由输入决定），否则 `corrected_args.aspect_ratio` 必须给出且等于下发值。**视频比例新增 `4:5` / `5:4` / `9:21`**（2026-10-21，HappyHorse t2v / r2v 的 `ratio` 枚举）。`aspect_ratios: None` 的含义是「schema 里的每个比例」，所以扩 schema 之前，先给所有会下发比例、原先未声明的模型写上原来的 6 个（`wan-2-0` → 整个 Seedance 系、`grok-imagine-video-1-5`、`cfdream-minimax-h3`、`cfgpu-minimax-h3`；Grok 与 cfdream 的取值没有文档佐证，只是保持原状），否则这三个值会被它们放行、到上游才被拒。只剩不下发比例的 i2v 模型（万相 2.6 / 2.7 i2v）保持 `None`。`test_tool_param_constraints.py::test_video_aspect_ratio_options_match_declared_ratios` 要求前端选项（除 `adaptive`）等于声明。可灵 `seconds` 下限为 3，故声明 `min_duration_seconds: 3`；上限 O1 为 10（`max_duration_seconds: 10`），V3 Omni 为 15 —— V3 Omni `extends` O1，所以它显式重声明 `max_duration_seconds: 15`，否则会静默继承 O1 的 10。
- `audio_format` / `sample_rate` / `bitrate` / `speed` / `volume` / `pitch`（`generate_audio`，seed-tts 2.0，2026-10-10）：按 `models/seed-tts-2-0/reference` 对齐。容器只有 `mp3` / `pcm` / `ogg_opus`（此前接受上游并不存在的 `wav` / `flac`，又把合法的 `pcm` 改成 `mp3`）；`ogg_opus` 是这次新加进 schema 的，字段描述要求模型**只在用户明确要求时**才换掉默认的 `mp3`，MiniMax 也接受它（上游写作 `opus`，见下一条）。采样率是封闭集合，`ogg_opus` 固定 48000 —— 所以缺省采样率随格式走，否则缺省请求本身就是一个会被拒的请求。`speed` / `volume` 线性映射为 `audio_params.speech_rate` / `loudness_rate`（`(倍数-1)*100`，倍数 0.5–2.0），`pitch` 进 `additions.post_process.pitch`，`bitrate` 进 `audio_params.bit_rate`（64000/160000，pcm 不收）；取默认值时一律不发，普通请求的 payload 与过去一字不差。`validation_corrections` 只修容器形状（格式、采样率、码率），语速/音量/音调越界仍是硬错误 —— 那是表达，夹到边界会改变意图。`additions` 在上游是 **JSON 字符串**，适配器先拼 dict 再 `json.dumps`；`model_specific` 因此改为按 payload 形状逐层合并（`req_params` → `audio_params` / `additions` → 其子对象，同 `wan_image` 的 `parameters`），原来的顶层 `update` 会让 `{"req_params": {...}}` 整个覆盖掉 `text` 和 `speaker`。上游提供发音词典（`additions.pronunciation_dict`），故与 MiniMax 同样声明 `pronunciation_control`。没有 `urlExpireTime` 时 `expires_at` 回退 1 小时（上游下载链接的真实有效期），而不是通用的 24 小时。测试：`tests/unit/test_audio_tts_adapter.py` 的 seed-tts 参数块。
- 同一组参数在 **MiniMax speech-2.8 HD / Turbo**（2026-10-10）：按 `models/minimax-speech-2-8-hd/reference` 对齐，沿用 seed-tts 那次的同一套约定 —— 统一 schema 保持宽松，逐模型的取值只在 `supports()` 里，`validation_corrections` 只修容器形状。参考文档是 MiniMax 的异步接口（`audio_sample_rate`），CFGPU 中转用的是同步接口的字段名（`input.audio_setting.sample_rate`），所以**字段名沿用中转、取值采用文档**。要点：`pcm` 与 `ogg_opus` 现在被接受（后者在上游叫 `opus`，`MIME` 表补了 `audio/ogg`），不再被改成 `mp3`；`opus` 的采样率只取 {8000, 16000, 24000}，缺省随格式改为 24000 —— 文档列的是 8000/12000/16000/24000/48000，但实测（2026-10-10）中转先按通用集合（8000–44100）校验 `sample_rate`，48000 直接报 `invalid params: sample_rate`，而 32000 过了参数校验后在上游以不透明的 400（`HandlerLBLocalHttpReqWithRetry`）失败、却仍回报 `usage`，所以只有两套集合的交集能同时过两道校验（opus + 24000、不带 `bitrate` 已实测成功：返回以 `OggS` 开头、带 `OpusHead` 的完整 Ogg/Opus 文件，可直接播放，故不像 pcm 那样附加采样布局）；`bitrate` 只对 mp3 生效，所以只在 mp3 时发送，其他格式显式传入就拒绝，而不是发一个上游会默默忽略的值；`speed` [0.5, 2]、`vol` (0, 10]、`pitch` [-12, 12] 越界都是硬错误。`emotion` 去掉了 `whisper`：2.8 HD / Turbo 支持其余 8 种（含 `fluent`，已确认；reference 里把 `fluent` 与 `whisper` 并列为「仅 2.6 生效」的那句已过时），`whisper` 只有 2.6 支持。schema 的 `emotion` 枚举不动 —— 它是工具级的并集，2.6 支持 `whisper`。2013 的补救文案同步去掉了 `whisper`。`model_specific` 原来是顶层 `update`，CLIENT_GUIDE 里那个 `{"input": {"pronunciation_dict": ...}}` 示例会把整个 `input`（含 `text`）覆盖掉；现在 `input` 逐键合并，`voice_setting` / `audio_setting` / `voice_modify` 再深一层。`channel` 仍固定发 1（上游默认 2），可经 `model_specific` 改。文本长度**不做本地校验**：文档的 5 万字符是异步接口的数字，中转走同步接口，本地写一个数只能是猜，超长交给上游拒绝。实测（2026-10-10）pcm 经中转确实以内联十六进制返回，内容是**无文件头的 s16le** 裸采样（`audio_size` = 采样率 × 声道 × 2 × 秒数，按小端解码才是平滑波形）。原先标的 `audio/L16` 按 RFC 2586 是大端，且不带采样率与声道，宿主拿到既解错字节序又无从播放；现在改标 `audio/pcm`，并在 pcm 的 `inline_media` 项上附 `sample_format` / `sample_rate` / `channels`（后两者取自 `extra_info`，描述实际返回而非请求）。其他格式的描述符形状不变。测试：`tests/unit/test_audio_tts_adapter.py` 的 speech-2.8 参数块。
- `voice`（`generate_audio`）：**缺省时也被钉进 `corrected_args`**（`audio_tts._voice_correction`）。不传 `voice` 等于把选择交给服务端，和 `model="auto"` 同形：适配器实际发送的默认音色只在 `payload` 里，而 `payload` 走 structuredContent，模型看不到，按调用方原始参数生成的审批卡也就没有音色这一行 —— 人批准的是一段谁都没选过的声音，MiniMax 的默认音色 `male-qn-qingse` 甚至不在 `list_voice_profiles` 的目录里。与 `with_audio` 不同，这里「只在缺省时补」是可表达的（`voice` 是 `Optional`，`None` 即委托），所以显式传入的音色从不改写，只去首尾空格。（当时它偏离了「缺省 `resolution` 不钉」的先例；该先例已于 2026-11-02 取消，见下文「输出规格总是钉死」。）`model="auto"` 时每个候选都按**自己的**默认音色修正，而各适配器的本地校验都接受自己的默认音色，所以路由结果不变。
- **关位的功能开关在无该功能的模型上静默剥离**（`base._FEATURE_SWITCHES` / `drop_inert_feature_switches`，2026-11-27）：`model_specific.layer_decomposition` 与 `model_specific.background` 的「开」位本身就是一个 canonical task（`layer_decomposition`；`transparent_output` / `transparent_source_edit`）。模型的 `tasks` 里一个都没有时，关位取值（`false` / `null` / `"off"`；background 另含 `"opaque"` / `"auto"` / `"none"`，字符串不分大小写）对它什么也没要求 —— 典型来源是审批卡在参数写好之后换了 model（从 Seedream 5.0 换到 Nano Banana，卡上还留着 `layer_decomposition: false`）。这时**剥离而不拒绝**：free-form 透传的模型原样下发会吃上游的未知字段 400，拒绝则让一个没有这个字段也能完整执行的请求失败。**开位永不剥离，且在无该功能的模型上拒绝**（`feature_switch_refusal`，基类 `supports()` 对所有图片 adapter 统一检查，i18n 码 `layer_decomposition_unsupported` / `transparent_background_unsupported`；`model="auto"` 因此路由到持有该 task 的模型）。此前只有 Seedream 检查 `layer_decomposition`、只有 Seedream 与 CF Image 2 检查 `background=transparent`，其余 adapter 把 `model_specific` 原样透传、上游静默忽略 —— 2026-11-30 现网 cf-image-2 + `layer_decomposition=true` 过了预检、被批准并计费，回来的是一张普通图，**有该功能的模型保留原值**（CF Image 2.5 的 `background: "opaque"` 是一个选择，它的默认值是 `auto`）。路由（`router` 按每个候选剥离后的请求判 `supports()` 与打分）、预检（`validate_request`）、正式提交（`TaskManager.create`）三处统一调用，因为 HIL 批准后的调用不会再预检、正式路径必须自己剥离；也因此不写进 `corrected_args`。数值 `0` 不算布尔关位。测试：`tests/unit/test_inert_feature_switches.py`。

  **默认值为什么是 `None`（`default_resolution`，2026-09-07）。** `resolution` 是 `supports()` 会读的字段，所以一个写死的全队默认值等于「每个模型都必须支持这一档，否则会被一个调用方根本没提的参数挤出 `model="auto"`」。MiniMax-H3 恰好是这种模型：它有 480P / 768P / 2K 三档，却没有 720p。于是统一 Schema 的默认值改成 `None`（= 「你来定」），真实档位落在 `adapter.yaml` 的 `default_resolution`（缺省 `720p`，与改动前完全一致，只有 MiniMax-H3 写 `768p`），由 `ModelAdapter.resolve_resolution(req)` 解析 —— 与 `duration_seconds` → `default_duration_seconds` 完全同构。**所有 adapter 读的都是 `self.resolve_resolution(req)`，不是 `req.resolution`。** 不这么做的代价不是抽象缺失，而是最朴素的一次调用 `generate_video(prompt=...)` 会绕开 `MiniMax-H3` 的 `default_for: [balanced]` 声明，而显式点名 `model="MiniMax-H3"` 又会直接报「不支持 720p」—— 和 `_T2V_DEFAULT_RATIO` 当初躲开的是同一个坑。`validation_corrections` 对 `resolution is None` 仍返回 `{}`（路由把非空修正当作「这个候选需要纠正」），但 `validate_only` 会在 `corrected_args` 里钉出解析后的档位，见下一段。

  **输出规格总是钉死（`task_manager._spec_pins`，2026-11-02）。** `generate_image` / `generate_video` 的 `corrected_args` 总是含 `aspect_ratio` 与 `resolution`，取正式调用实际使用的值，不论调用方是否传入：视频分辨率取 `resolve_resolution()`，比例取 `ModelAdapter.effective_aspect_ratio()` —— 不发比例的模型（万相 2.6/2.7 i2v、HappyHorse i2v / video-edit）覆盖为 `adaptive`，所以预检不会报告一个上游收不到的比例（万相 videoedit 会发显式比例，不在此列）。取值基于 adapter 修正之后的请求，且不覆盖已有修正。此前缺省的视频分辨率和默认的 `adaptive` 只出现在 `payload`（structuredContent，模型看不到），按调用方参数生成的审批卡没有画幅/分辨率两行。这推翻了「缺省分辨率是委托出去的选择、不钉」的旧规则，理由与 `voice`、委托 `model` 的钉死相同：委托模型时 `model` 与档位一起钉死，二者不会错位；钉出的值正是本来就会发送的值，所以 `{**args, **corrected_args}` 生成的 payload 逐字节一致（`test_omitted_aspect_ratio_and_resolution_are_pinned_to_what_runs` 覆盖全部图片与视频模型）。代价：人在卡片上改了模型时会带上旧模型的档位，新模型不支持则明确报错。钉死放在 `_corrected_args` 而非 `validation_corrections`，因为后者被路由读作「需要纠正」，无实际变化的钉死放进去会让原样可接受的模型降级。

  **`aspect_ratios`：画幅比例与分辨率同样按模型声明（2026-10-09）。** 图片与视频 `adapter.yaml` 可声明
  `aspect_ratios: [...]`，基类 `supports()` 统一检查，`None` 表示接受 schema 的全部比例；`adaptive` 永不列出、总是放行，
  其含义由各 adapter 决定（否则默认值本身就可能被拒）。`validate_only` 回退到声明中**形状最接近**的比例（宽高比取对数比较，
  平局时正方形归横向），不再一律回退 `1:1`。以前比例集合散在 8 处代码里，其中 CF Image 2 / Nano Banana、Seedream、
  万相 2.7 图像只在 `validation_corrections` 里检查：预检会纠正，正式调用却原样发出 —— Nano Banana 把不支持的比例发给
  上游，Seedream 与万相 2.7 图像把 `9:21` / `3:1` / `1:3` 静默画成正方形（2048x2048）。声明：Seedream 全族与万相 2.7 图像 8 种、
  CF Image 2 11 种、Nano Banana 6 种、万相 2.7 t2v/r2v/videoedit 5 种、万相 2.6 t2v 仅 16:9、万相 2.6 r2v 3 种、可灵 3 种
  （16:9 / 9:16 / 1:1，见 `kling-v3-omni/reference`）；其余模型未声明。`list_models` / `list_model_profiles` 发布该字段。
  `test_aspect_ratios.py` 对每个图片、视频 adapter 双向探针。

  **预检路由按原始请求打分。** `model="auto"` 的 `validate_only` 以前先对每个候选套用它的 corrections 再打分，而 corrections
  里含「钉住」（`adaptive` → `16:9`、可灵的 `with_audio`）与改值（Seedance 2.5 首帧时改成 `adaptive`），于是预检与正式调用
  在 450 个请求的矩阵里有 102 个选了不同模型。现在候选一律按原始请求打分；只有没有任何候选原样接受时，才退而选需要纠正的
  候选。改后两条路径在全部 450 个请求上选中同一模型。正式调用的路由变化 27 处：图片 `9:21` / `3:1` / `1:3` 从 Seedream 5.0
  Flash 改到 CF Image 2，带首帧、`best` 的视频 `4:3` / `3:4` / `21:9` 从可灵改到 Seedance 2.0 Fast 或 Grok。

  **`480p` / `768p` / `2k` 是 MiniMax-H3 的一等原生取值，不是别名。** `768p` / `2k` 从前是靠「声明 720p/1080p，再在 `build_payload` 里翻译成 768P/2K」实现的，结果是：要 720p 的调用方被静默按 768P 出片和计费，而这个模型的原生档位反而没有拼法。现在 adapter 只做 `.upper()`，翻译表已删除。其他模型**不**接受 `768p` / `2k` —— `supports()` 拒绝，`validate_only` 通过 `validation_corrections` 回退到「不高于请求值的最近一档」（`768p` → `720p`，`2k` → `1080p`，Seedance 2.0 fast 这种没有 1080p 的则 `2k` → `720p`）。档位次序表是 `adapters/base.py` 的 `_RESOLUTION_ORDER`，**必须与统一枚举逐一对应**：漏一个不会报错，只会让那一档静默跳过回退，`validate_only` 于是放行一个正式调用必然拒绝的请求（`test_resolution_order_covers_the_whole_schema_enum` 钉住这一点）。

  **封闭取值的拼写一律纠正而不报错（2026-09-30）。** 一个只在大小写、首尾空格（画幅比例还有分隔符）上与某个成员不同的值，指向的就是那个成员，没有第二种解读 —— 拒绝它只会让调用方多花一轮（在宿主的预检后面，就是一张作废的审批卡）去学一种拼写。起因是 `resolution="480P"`：图片档位大写（`2K`）、视频档位小写（`480p`），而 MiniMax-H3 的模型卡写的是 `480P`。实现是 `tool_registry.Folded(*choices, ratio=False)`：`Annotated[Literal[choices], BeforeValidator(...)]`，发布出去的 `enum` 不变，匹配不上任何成员的值照旧报 `literal_error`。覆盖 `resolution`（图/视频）、`aspect_ratio`（图/视频；`16：9`、`16/9`、`16x9`、`16×9`、`16 : 9` 都折成 `16:9`）、`quality_tier`、`audio_format`、`emotion`、`analysis_depth`、`list_models.task_type`、`list_model_profiles.media_type` / `match`、`list_voice_profiles.gender` / `age`。**每个入口都要折一次**，因为它们不经过同一处校验：schema（Mode B 与 `generate_*` 服务）；FastMCP 签名（Mode A 在服务之前按签名校验，所以 `understand_vision` / `list_voice_profiles` 的签名改用同一组别名）；接收裸字符串的服务函数（`list_models` / `list_model_profiles` / `list_voice_profiles`，Mode B 与 CLI 绕过 schema，用公开的 `fold_choice`）；CLI（`cli/choices.schema_choice` 从 schema 读取取值并 `case_sensitive=False`，顺带补齐了手抄列表漏掉的 `1K` / `1.5K`、`3:2` / `2:3` / `21:9`、`audio` / `understand`）。**模型名同理**：`AdapterRegistry.get` 在精确匹配之后按「去空格 + casefold」回退（`_by_folded`），两个模型折叠后撞名时该键记为 `None` —— 撞名只会退回报错，绝不会解析到错的模型；候选列表与 `list_voice_profiles(model_ids=…)` 都经 `registry.get` 解析。**不折叠的**：`voice`（有的音色 id 合法地只差大小写或尾部空格）和 `CanonicalTaskId`（本就全小写蛇形，且契约测试按 `get_args` 读它）。测试：`tests/unit/test_spelling_folding.py`。
- `first_frame` / `last_frame` 与 `reference_*` 互斥（MiniMax-H3、Seedance 家族、HappyHorse）：拒绝理由统一由 `adapters/base.py` 的 `frames_vs_references_reason()` 生成（2026-09-30）。**两者不能互相替换**：首帧是视频原样的开场画面，参考图只把主体带进一个重新构图的新镜头，意图写在 prompt 里，只有调用方看得到 —— 服务端替它选一个，就是又一次「看起来合理、照样计费、却不是要的那条视频」的静默替换（`validation_corrections` 的注释明确把这类改动留作硬错误）。但光说 mutually exclusive 等于让调用方去猜，猜错一次就多一轮。所以理由里把两条路都写成具体的参数改法：① 图片是主体 → 移入 `reference_images`、删首尾帧、其余 `reference_*` 保留；② 图片是开场画面 → 保留首尾帧、删全部 `reference_*`，删的是 `reference_audios` 时点明「不再驱动配音/对口型」。本模型走不了的那条路改为指名换模型：HappyHorse 按场景分成独立模型，两条路分别指向 `happyhorse-1.0-r2v` / `happyhorse-1.0-i2v`（且这个检查提前到分场景判断之前，i2v / r2v 原先只报一半冲突）；Seedance 1.5 Pro 的 `inputs:` 不收参考素材，路线 ① 从注册表取一个同系列、声明 `reference_to_video` 的模型举例，不写死、不列全表。**第三条路（2026-10-27）**：这条拒绝是**该模型的参数约束**，不是任务做不到 —— 只给 ①② 时，「用户给了多张参考、指定其中一张作首帧」的请求被 agent 读成「模型不支持」，而多模态参考完全可以靠提示词做到。理由开头因此写明 `as parameters on this model; the request itself is still achievable`，并加路线 ③「图片要作首/尾帧、其余参考也要保留」：(a) 改用能同时接受这组素材的模型 —— `models_accepting_frames_with_references()` 用**只含素材槽**的探测请求逐个跑其他视频模型的 `supports()`（分辨率/比例/时长照常按模型调整，不参与判断），从注册表实时得出，不写死；`ModelAdapter.pins_frames_with_references = False` 的模型（Grok：`first_frame` 只是 `refer_images[0]`，与参考图并列时不再是首帧）排除在外；探测期间用 `ContextVar` 防止被探测模型自己的拒绝理由再次探测全队；(b) 把首/尾帧图也放进 `reference_images`、`image_refs` 起名、prompt 写「以 [[名字]] 作为视频首帧」，并注明由提示词还原、不保证逐像素一致。**schema 自动矫正被 prompt 点名的首/尾帧（2026-10-27）**：生产上 MiniMax-H3 收到 `first_frame` + 两张立绘 + 两段音色，prompt 写「首帧参考 [[m_14ad8213]]」——首帧没有名字列表，这个占位符在任何模型上都解析不了，H3 又不收首帧 + 参考，请求处处失败；但调用方其实已经在走路线 ③，只是槽位放错。`tool_registry._fold_named_frames` 因此在 `_validate_video_refs` 之前把被点名的帧移到 `reference_images` 最前（首帧在尾帧前），以帧的值作 `image_refs` 名字；preflight 与正式调用一致，改写记在 `GenerateVideoInput._schema_corrections`，由 `_corrected_args` 合并进 `corrected_args`（排在 adapter 的修正之前）。触发条件：在场的每个帧都被点名、另有参考素材、帧的值没有已经指向某个参考、`image_refs` 与旧参考或「帧 + 旧参考」对齐；否则不动，占位符报错改为明说「帧不能用 [[...]] 点名」。单独一个首帧不折叠（那会把图生视频变成参考生视频）。**校验顺序**：首/尾帧与参考素材同时出现、又不满足折叠条件时，由这一冲突引起的名字错误（`[[帧的值]]`、或把帧当参考图列进 `image_refs` 导致长度不符）在 schema 层**推迟**（`GenerateVideoInput._deferred_frame_refs`），`check_prompt_refs` 也不拿它们判模型；`validate_request` 在 `supports()` 之后才报。于是不收这种组合的模型（H3、Seedance、HappyHorse）先报互斥冲突——照它的路线改完，这些名字错误自然消失；收这种组合的模型（可灵、`wan2.7-r2v`）随后报「帧不能用 [[...]] 点名」。与冲突无关的占位符错误（拼错的名字）仍在 schema 层直接拒绝。代价：可灵 / `wan2.7-r2v` 本可原生锁帧，这样会失去精确锁定——但原请求在它们上面同样因占位符被拒。测试：`tests/unit/test_fold_named_frames.py`。

任务目录新增 `framed_reference_video`（「这些参考 + 其中一张作首/尾帧」，`requires: {all: [reference_images]}`），`test_video_inputs.py` 双向钉住「声明 `reference_to_video` 且有 `reference_images` 槽」⟺ 声明该任务 —— 默认所有多参考模型都能做，缺了它的模型对按任务筛选的 agent 就不可见；路线 ③ 换模型时点名 `tasks 含 framed_reference_video 的模型`。同一口径写进 `media_tasks.yaml`（`image_to_video` / `first_last_frame` 的 description、`reference_to_video` 的 prompt_guidance）、`first_frame` / `last_frame` 字段说明、Seedance / H3 模型卡与两个 skill。测试：`tests/unit/test_frames_vs_references.py`。
- `quality_tier`：**双重身份**——既是 `model="auto"` 的路由打分输入（`router.py`），也被部分 adapter 映射进 payload，**选定模型后仍然生效**：`KlingVideoAdapter` → `mode`（`best` → `pro`，其余 `std`），`GptImage2Adapter` → `quality`（`fast`/`balanced`/`best` → `low`/`medium`/`high`），`WanImageAdapter` → `parameters.thinking_mode`（`fast` → `false`，其余 `true`；且只在纯文生图场景下发，那是上游唯一承认它生效的场景）。三档与这些 API 自身的档位一一对应，故复用该参数而不新增一个近义的 `quality` 工具参数。其余 adapter 不读取它，选定模型后即为纯路由偏好。两处映射都写在 `payload.update(req.model_specific)` **之前**，故 `model_specific` 仍可覆盖。
- `resolution`（图片）：**必须在 `build_payload` 里显式下发**——图片 API 按分辨率档位分段计价（GPT Image 2：1K/2K/4K 三档），adapter 漏读该字段不会报错，只会让每次调用都静默落到模型自身的默认档，且账单与预期不符。`SeedreamAdapter` 映射为像素 `size`，`WanImageAdapter` 同样映射为像素 `size`（分隔符是 `*`，且档位表是按每档总像素预算算出来的，不是抄来的），`NanoBananaAdapter` 映射为 `image_size`，`GptImage2Adapter` 原样下发 `resolution`（三档都是字面量 `1K` / `2K` / `4K`，空串会被上游判参数错误——早期版本把 `1K` 翻成 `""`，上游回的正是 `resolution 参数必须为 '1K'、'2K' 或 '4K'`）。注意 `ModelAdapter.supports()` 里的 `resolutions` 声明式校验**只对视频生效**（`isinstance(req, GenerateVideoInput)` 分支内），图片侧默认不做本地取值拦截（`SeedreamAdapter` 与 `WanImageAdapter` 在各自的 `supports()` 里自行拦截，见下）：统一 Schema 比单个模型宽（`3K` 之于 GPT Image 2、`21:9` 之于 GPT Image 2 / nano-banana），这些值原样上行、**由上游拒绝**。
- `duration_seconds`（视频）：允许 `-1`（智能时长，`SeedanceVideoAdapter` 直接透传）。Pydantic 校验器只卡**全机队最宽**的范围 4–30（来自 `doubao-seedance-2-5`，单段 30 秒直出）；**每个模型真实的上限写在各自 `adapter.yaml` 的 `max_duration_seconds`**（缺省 15 = 2.5 之前的全局上限，故其余模型行为不变；`doubao-seedance-1-5-pro` 为 12），由 `ModelAdapter.supports()` 统一拒绝。这样超限在本地报错而不是被上游 POST 拒绝，且 `model="auto"` 能绕开时长不够的模型。**`-1` 只有 Seedance 系列接受**（`ModelAdapter.accepts_smart_duration`，类属性，`SeedanceVideoAdapter` 为 True；`happyhorse-1.0-video-edit` 也为 True，因为它的时长跟随源视频、根本不下发）。其余模型由基类 `supports()` 一处统一拒绝，理由里写明「必须显式给出 4–{max} 秒」—— 服务端不替调用方挑一个计费时长，所以理由要携带能直接照做的范围。此前这条检查散落在 8 个适配器里、各用内部 `adapter_id` 报错，而超上限的理由对所有模型都建议「或传 -1」，把不支持的模型从一个拒绝引向下一个；现在只对接受 `-1` 的模型提它。测试：`tests/unit/test_video_duration.py`。
- **输入校验（视频）**：CFGPU 上游 API 会**按 `content` 数组形态在服务端推导 `task_type`**（如带 `reference_video` → `r2v`），客户端从不传 `task_type`。所以 `SeedanceVideoAdapter.supports()` 在本地检查请求用到的每个素材槽是否在模型的 `inputs:` 里，不在则直接拒绝（如 `doubao-seedance-1-5-pro` 不收参考素材，传 `reference_videos` 得到 `doubao-seedance-1-5-pro does not accept reference_videos`，而非上游 `the specified task_type r2v does not support model ...`）。这也让 `model="auto"` 路由跳过不支持该场景的模型。（2026-10-09 之前这里是「把场景映射成能力名再查 `capabilities`」，见 §3.1。）
- **`omni_reference_task_type`（仅 Seedance 2.5）**：2.5 把全模态参考任务再细分为 reference / edit / extend 三个子任务，后两者约束 ratio/duration（extend 要 `ratio=adaptive`，edit 还要 `duration=-1`，且都要求至少一个参考视频）。**不是工具参数**，由 `SeedanceVideoAdapter._omni_reference_task_type()` 在 `build_payload` 里**按最终参数推导**：非全模态（文生、首帧/首尾帧）不发该字段 —— 它只为全模态任务定义；无参考视频或 `aspect_ratio` ≠ `adaptive` → `reference`（此时 edit/extend 必然不成立，声明它零成本）；其余 → `auto`，交给模型按提示词判定。**ratio/duration 只能证明 `reference`，永远证明不了 edit/extend**：`adaptive` / `-1` 同时也是这个模型的默认值，对 reference 同样合法，把它们映射成 `edit` 等于把每个没指定比例的普通参考调用都声明成编辑，然后吃 `TaskTypeMismatch`。edit/extend 的意图在提示词里，只能由调用方经 `model_specific={"omni_reference_task_type": ...}` 显式声明（覆盖推导值）。
  - **推导发生在真实提交那一刻，不是 preflight 时**。`build_payload` 在 preflight 和正式提交各跑一次、各用当时的 req；preflight 的值只出现在 `payload` 里供 HITL 卡片展示，**不进 `corrected_args`**（它不是工具参数）—— 用户在卡片上改了 ratio，提交时就重新推导。反过来，推导读的就是 ratio，所以 `validation_corrections` **永远不会因为推导去改 ratio**（`test_seedance_2_5_corrections_touch_ratio_only_for_a_declared_edit_or_extend`）。
  - **显式声明按最终参数校验**（`supports()` 中的 `_check_declared_omni_task_type`）：未知取值、非全模态场景、edit/extend 无参考视频或 ratio 非 `adaptive`、edit 的 duration 非 `-1` 都本地拒绝。这防的是 host 把 preview 里的 `edit` 冻结进 `model_specific`、随后用户在卡片上改了 ratio —— 否则它会在任务创建后异步失败。preflight 对**合法的**显式 edit/extend 给出 `corrected_args`（`aspect_ratio: adaptive`，edit 另加 `duration_seconds: -1`），与首帧场景同一套回退；正式提交拿原始参数则直接拒绝，同样在 POST 之前。早期 Seedance 版本不发、也不校验该字段。

> 前端 HITL 的参数取值范围以 `tool_param_constraints.json` 描述：按 `工具→模型→args` 列出每个通用参数对应该模型的真实取值范围；`watermark`、`n` 作为通用参数列在支持模型的顶层 args（`n` 只列在带 `multi_image_group` 能力的模型上——seedream 系与 `wan2.7-image`，且上限逐模型不同：seedream 15、`wan2.7-image` 12；gpt/nano 均不列），`model_specific` 下直接列模型私有子字段（如 `seed`、`sample_mode`、`response_format` 等），层次与工具调用的 `model_specific` 参数一致：嵌套对象照调用时的形状嵌套（`wan2.7-image` 写成 `"parameters": { "seed": {…} }`），不再有 `fields` 包装或点号键；带 `type` 的是字段规格，不带 `type` 的是嵌套层，其 `note` 说明该层本身。新增模型或调整参数时同步该文件——每条 args 的取值都应能用对应 adapter 的 `supports()` 复核。

---

### 调试 MCP 协议

```bash
# 启动 Inspector（需要 Node.js）
npx -y @modelcontextprotocol/inspector --env CFGPU_API_TOKEN=sk-... cfgpu-mcp

# 建议测试顺序：
# 1. initialize      确认握手
# 2. tools/list      确认工具注册（工具名为 generate_image 等原始名称）
# 3. list_models {}  不消耗 API quota，快速验证 registry
# 4. generate_image {"prompt":"test","wait":false}  验证 API 连通性
```

### 记录完整 HTTP 请求（dry-run 模式）

```bash
# 启动时设置 CFGPU_DRY_RUN=1，所有 POST 请求都会在 INFO 日志中打印完整 URL 和 payload，
# 然后照常发送。配合 CFGPU_LOG_LEVEL=INFO 查看输出。
CFGPU_DRY_RUN=1 CFGPU_LOG_LEVEL=INFO cfgpu generate image "test"
# stderr 输出示例：
# INFO cfgpu_mcp.client.cfgpu_client - DRY-RUN POST https://www.cfgpu.com/userapi/v1/v1/images/generations
# {
#   "model": "seedream-v3",
#   "prompt": "test",
#   ...
# }
```

### 记录完整 API 响应（验证 adapter / card.md）

```bash
# 设置 CFGPU_LOG_RESPONSES=1，每次 HTTP 响应（POST 和轮询 GET）的完整响应体
# 都会以缩进 JSON 在 INFO 日志中打印，便于核对 adapter.parse_response 的取值路径
# 和 card.md 里描述的响应结构是否与真实 API 一致。配合 CFGPU_LOG_LEVEL=INFO 查看。
# （未设置该变量时，完整响应仍在 DEBUG 级别记录。）
CFGPU_LOG_RESPONSES=1 CFGPU_LOG_LEVEL=INFO cfgpu generate image "test"
# stderr 输出示例：
# INFO cfgpu_mcp.client.cfgpu_client - CFGPU response [POST https://.../v1/images/generations]:
# {
#   "data": [{"url": "https://cdn.cfgpu.com/img-abc.png"}],
#   "usage": {"total_tokens": 100}
# }
```

### 运行测试

```bash
# 全部单元测试（无需 API Token）
pytest tests/unit/ -q

# 单个文件
pytest tests/unit/test_openai_tools.py -v

# 集成测试（需要真实 Token）
CFGPU_API_TOKEN=sk-... pytest tests/integration/ -v
```

---

## 附录：设计决策记录

**为什么 tools/ 层要重声明所有参数，而不是直接传 Pydantic 模型？**
FastMCP 0.x 通过函数签名内省来生成 JSON Schema，不支持以 Pydantic 模型作为参数类型。未来 FastMCP 版本若支持，tools/ 层可以大幅简化。

**为什么 DB 用 SQLite 而不是内存 dict？**
CLI 的异步工作流：`cfgpu generate video ... --no-wait` 拿到 task_id，进程退出；几分钟后 `cfgpu task wait <task_id>` 需要恢复状态。进程间共享状态必须持久化。SQLite 无需额外服务，满足单机场景。多 agent 并发访问同一文件时，WAL 模式（`PRAGMA journal_mode=WAL`）保证并发读写安全；如需完全隔离，各 agent 在各自 config.yaml 的 `task_db.url` 指向不同的 SQLite 文件。

**为什么 `_merge_extends()` 要在合并后的 dict 里保留 `extends` 字段？**
`_instantiate()` 分两步工作：先用 `adapter_id` 在 `_PYTHON_ADAPTERS` 里查找 Python 类，找不到时沿 `extends` 链逐级向上查找父 ID。如果 `extends` 被清除，variant 模型（如 `wan-2-0-fast`）就找不到对应的 `SeedanceVideoAdapter`，会 fallback 到 `GenericAdapter`，导致视频 payload 构建错误。注意必须遍历整条链（见 5.3），孙级变体如 `nano-banana-pro-premium` 的 Python 类位于祖父 `nano-banana-2` 上。

**为什么 `cfgpu_model_id` 只允许在 `build_payload()` 里出现？**
防止 `cfgpu_model_id` 污染到用户界面或日志。它是 CFGPU API 内部实现细节，会随版本更迭变化，且部分模型的 `cfgpu_model_id` 就是厂商原始 model 名（如 `nano-pro-official`），不适合直接暴露。调用方只需要知道 `model_name`（唯一对外的公开标识，见 §3.1）；`adapter_id` 同样是内部注册表 key，不对外暴露。
