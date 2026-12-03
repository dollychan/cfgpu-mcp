# Doubao Seedream 5.5

Doubao Seedream 5.5 是字节跳动的同步图像创作模型。在 Seedream 5.0 Pro 的单图创作能力（文生图、单图生图、2–10 张参考图的多图生图）之上，新增**原生 RGBA 透明图输出**（文生图、图生图均可，输入图无需带透明通道）与更强的**图层拆分**（1 张底图 + 最多 99 个图层，可选富文本 OCR）。

## 基本信息

| 属性 | 值 |
|------|-----|
| 任务类型 | image |
| CFGPU 模型 ID | `Doubao-Seedream-5.5` |
| 同步/异步 | 同步（`is_async: false`，POST 响应即返回结果，无 task_id、无需轮询） |
| 任务（tasks） | text_to_image, image_to_image, multi_image_fusion, layer_decomposition, transparent_source_edit, transparent_output |
| 输出档位 | 1K、1.5K、2K |
| 成本档位 | 2/5 |
| 速度档位 | 3/5 |

## 能力说明

| 能力 | 说明 |
|------|------|
| **text_to_image** | 纯文本生成单张图像 |
| **image_to_image** | 单张参考图 + 文本生成图像 |
| **multi_image_fusion** | 多张参考图片（2–10）+ 文本提示词生成单张图片 |
| **layer_decomposition** | 将一张输入图拆分为 1 张底图和最多 99 个带透明通道的独立图层 |
| **transparent_output** | 文生图 / 图生图直接输出带透明通道的 RGBA 图（PNG）；参考图最多 10 张，无需带透明通道 |
| **transparent_source_edit** | 基于带透明通道的输入图继续编辑，并输出透明 PNG |

提示词除中英文外还支持俄语、阿拉伯语、菲律宾语、泰语、土耳其语、韩语、马来语、西班牙语、葡萄牙语、印尼语、法语、德语、越南语、日语。建议中文不超过 300 字、英文不超过 600 词。

### 不支持的能力

- ❌ **区域编辑**（`regions`）：交互编辑（坐标 / 框选）仅 Seedream 5.0 Pro / Flash 支持，传入 `regions` 是硬错误
- ❌ **组图生成**（`sequential_image_generation` 不可配置；`n>1` 被静默忽略，只生成一张）
- ❌ **流式输出**（`stream: true`）
- ❌ **联网搜索**

### 透明背景

`model_specific={"background": "transparent"}`。输出格式默认即为 PNG；同时设置 `output_format: "jpeg"` 会被本地拒绝。
`background` 可选 `auto`（默认，模型按提示词与 `output_format` 判断）、`transparent`、`opaque`。
提示词只描述前景主体及其边缘，不要描述背景或场景——写了背景就会被画出来。

### 图层拆分

`model_specific={"layer_decomposition": true}`，必须且只能传入 1 张 `reference_images`（png / jpeg，总像素 [512x512, 6000x6000]）；prompt 可为空（为空时自动识别主要元素）。结果仅返回按顺序排列的 `urls`：第一个为底图，后续为透明 PNG 图层。

- `size`：仅档位，`auto`（默认，按原图尺寸输出）/ `1K` / `1.5K` / `2K`；不支持精确像素。
- `layer_decomposition_options.max_images`：本次最多输出的图片总数（含底图），`[2, 100]`，默认 30；值越大拆得越细。上游按该值预扣 IPM。
- `layer_decomposition_options.text_recognition`：`true` 时对规整文字图层额外返回富文本 OCR（文本与样式）。
- 图层拆分时**不能**传 `background`（上游报错，本地先拒绝）；`layer_decomposition_options` 不配合 `layer_decomposition: true` 使用也会被拒绝。
- 任一图层失败则整体报错，不支持部分成功。

## 参数映射

| 统一 Schema 字段 | 上游字段 | 说明 |
|------------------|----------|------|
| prompt | prompt | 直接映射；图层拆分时可为空 |
| aspect_ratio | size | 与 resolution 一起查表，组合进 size 的精确像素值 |
| resolution | size | `1K` / `1.5K` / `2K` 映射成精确像素（与 5.0 Pro 同一张表），档位名不上行；图层拆分时上行档位名 |
| reference_images | image | 单张为 string，多张为 array（最多 10） |
| n | — | 单图模型；`n>1` 静默忽略 |
| regions | — | 不支持，硬错误 |
| watermark | watermark | 直接映射 |
| model_specific | 顶层字段 | 严格校验，见下表 |

### model_specific（严格 schema，未知键被拒绝）

| 键 | 取值 | 说明 |
|----|------|------|
| response_format | `url` / `b64_json` | 默认 `url` |
| output_format | `png` / `jpeg` | 默认 `png`；图层拆分时只控制底图格式 |
| background | `auto` / `transparent` / `opaque` | 默认 `auto`；图层拆分时不可传 |
| layer_decomposition | boolean | 图层拆分开关 |
| layer_decomposition_options | `{max_images: 2–100, text_recognition: bool}` | 仅图层拆分时有效 |
| size | `1K` / `1.5K` / `2K` / `WxH`；图层拆分时 `auto` / 档位 | 精确像素需总像素 ∈ [921600, 8294400]（[1280x720, 2880x2880]）且宽高比 ∈ [1/16, 16]；16:9 最高 3840x2160 |
| optimize_prompt_options.mode | `standard` | 仅支持 standard |
| safety_identifier | string（≤64） | 终端用户标识（建议哈希） |

### 档位像素表（与 Seedream 5.0 Pro 相同）

| 分辨率 | 1:1 | 4:3 | 3:4 | 16:9 | 9:16 | 3:2 | 2:3 | 21:9 |
|--------|-----|-----|-----|------|------|-----|-----|------|
| 1K | 1024x1024 | 1152x864 | 864x1152 | 1424x800 | 800x1424 | 1248x832 | 832x1248 | 1568x672 |
| 1.5K | 1536x1536 | 1792x1344 | 1344x1792 | 2048x1152 | 1152x2048 | 1872x1248 | 1248x1872 | 2352x1008 |
| 2K | 2048x2048 | 2368x1776 | 1776x2368 | 2816x1584 | 1584x2816 | 2496x1664 | 1664x2496 | 3136x1344 |

## 参考图要求

- 格式：jpeg、png、webp、bmp、tiff、gif、heic、heif（图层拆分仅 png、jpeg）
- 宽高比 [1/16, 16]，宽高 > 14px，大小 ≤ 30MB，总像素 ≤ 6000x6000

## 调用示例

```bash
curl --location 'https://api.cfgpu.com/userapi/v1/images/generations' \
--header 'Content-Type: application/json' \
--header 'Authorization: Bearer <API_KEY>' \
--data '{
    "model": "Doubao-Seedream-5.5",
    "prompt": "星际穿越，黑洞，黑洞里冲出一辆快支离破碎的复古列车，抢视觉冲击力，电影大片，末日既视感，动感，对比色，oc渲染，光线追踪，动态模糊，景深，超现实主义，深蓝",
    "response_format": "url",
    "size": "2K",
    "stream": false,
    "watermark": true
}'
```

## 约束与限制

| 限制项 | 值 |
|--------|-----|
| 参考图数量上限 | 10 张 |
| 图层上限 | 1 张底图 + 99 个图层 |
| 默认限流 | 50 IPM |
| 输出图片链接有效期 | 24 小时 |

## 响应结构

```json
{
  "model": "Doubao-Seedream-5.5",
  "created": 1757321139,
  "data": [
    {"url": "https://...", "size": "2048x2048", "output_format": "png", "background": "opaque"}
  ],
  "usage": {"generated_images": 1, "input_images": 0, "output_tokens": 16384, "total_tokens": 16384}
}
```
