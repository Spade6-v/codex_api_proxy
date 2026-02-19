# Codex Responses API → Chat Completions API 兼容代理

> **版本 1.0.0** · 让 [OpenAI Codex CLI](https://github.com/openai/codex) 无缝对接任何 OpenAI 兼容的 Chat Completions API 后端

## 概述

OpenAI Codex CLI 使用的是 OpenAI 专有的 **Responses API**（基于 SSE 事件流），而大多数第三方 LLM 服务（如 GLM、DeepSeek、Ollama、vLLM 等）只提供标准的 **Chat Completions API**。两者在请求格式、响应格式、流式事件协议上存在显著差异。

本代理作为中间兼容层，**实时双向转换**这两种协议，使 Codex CLI 能够透明地使用任何 OpenAI 兼容后端，包括完整的思维链（Chain-of-Thought）显示和工具调用（Function Calling）支持。

```
┌─────────────┐     Responses API (SSE)     ┌──────────────┐     Chat Completions API     ┌─────────────┐
│  Codex CLI   │ ◄─────────────────────────► │  本代理 :8080 │ ◄──────────────────────────► │  LLM 后端    │
│  (TUI/终端)   │    POST /v1/responses       │  (Python)     │    POST /v1/chat/completions │  (GLM 等)    │
└─────────────┘                              └──────────────┘                              └─────────────┘
```

## 核心特性

### ✅ 完整的协议转换

| 功能 | 支持状态 | 说明 |
|------|---------|------|
| 文本对话 | ✅ | 普通问答，流式/非流式 |
| 思维链（Reasoning） | ✅ | `reasoning_content` 字段 + `<think>` 标签双重支持 |
| 工具调用（Function Calling） | ✅ | 多工具并行调用、增量参数流式传输 |
| 多轮对话历史 | ✅ | 完整的 function_call / function_call_output 历史转换 |
| 图片输入 | ✅ | input_image → image_url 格式转换 |
| Token 用量统计 | ✅ | 包括 reasoning_tokens 细分 |
| 模型列表 | ✅ | 直接代理 /v1/models |
| 健康检查 | ✅ | GET /health |

### ✅ 思维链（Chain-of-Thought）显示

代理支持两种思维链格式，自动检测并转换为 Codex TUI 可显示的格式：

1. **`reasoning_content` 字段**（GLM、DeepSeek-R1 等）：模型在 `delta.reasoning_content` 中返回思维过程
2. **`<think>...</think>` 标签**（QwQ、部分开源模型）：模型将思维过程包裹在 `content` 字段的 `<think>` 标签中

代理会自动注入 `**Thinking**` 标题头，确保 Codex TUI 正确渲染思维链（而非隐藏在转录视图中）。

### ✅ 工具调用兼容

- **请求方向**：Responses API 的扁平工具格式（`name`/`description`/`parameters` 在顶层）→ Chat Completions 的嵌套格式（`function` 子对象）
- **响应方向**：Chat Completions 的 `tool_calls` 增量 → Responses API 的 `function_call_arguments.delta` 事件流
- **不支持的工具类型**自动过滤：`local_shell`、`web_search`、`custom` 类型被静默跳过
- **无工具调用能力的模型**：设置 `FORWARD_TOOLS = False` 可将工具定义合并到 system prompt 中

---

## 快速开始

### 1. 安装依赖

```bash
pip install flask requests
```

### 2. 配置代理

编辑 `api_proxy.py` 顶部的配置：

```python
# 目标 LLM API 地址
TARGET_API_BASE = "http://your-llm-api.com/v1"

# 是否将工具定义转发给目标 API（如果模型支持 function calling 设为 True）
FORWARD_TOOLS = True

# 调试选项
DEBUG_FULL_REQUEST = True   # 在控制台打印请求摘要
DEBUG_DUMP_FILE = "/tmp/codex_proxy_last_request.json"  # 保存最近一次转换后的请求
```

### 3. 启动代理

```bash
python api_proxy.py
```

代理将在 `http://localhost:8080` 启动。

### 4. 配置 Codex CLI

编辑 `~/.codex/config.toml`：

```toml
profile = "my_provider"

[model_providers.my_provider]
name = "my_provider"
base_url = "http://localhost:8080/v1"    # 指向代理
wire_api = "responses"                    # 必须使用 responses

[profiles.my_provider]
model = "your-model-name"
model_provider = "my_provider"
model_reasoning_effort = "high"
model_supports_reasoning_summaries = true  # 启用思维链显示
model_reasoning_summary = "detailed"       # 详细显示思维链
```

### 5. 启动 Codex

```bash
codex
```

---

## 架构详解

### 请求转换流程（Codex → LLM）

```
Responses API 请求                          Chat Completions 请求
┌──────────────────────┐                   ┌──────────────────────────┐
│ {                     │                   │ {                         │
│   "model": "glm-5",  │                   │   "model": "glm-5",      │
│   "instructions": "…",│  ─────────────►  │   "messages": [           │
│   "input": [          │   convert_       │     {"role": "system",    │
│     {"type":"message",│   responses_     │      "content": "…"},     │
│      "role":"user",   │   to_chat()      │     {"role": "user",      │
│      "content":[…]},  │                   │      "content": "…"},     │
│     {"type":          │                   │     {"role": "assistant", │
│      "function_call", │                   │      "tool_calls": […]},  │
│      …},              │                   │     {"role": "tool",      │
│     {"type":          │                   │      "tool_call_id":"…",  │
│      "function_call_  │                   │      "content": "…"}      │
│      output", …}      │                   │   ],                      │
│   ],                  │                   │   "tools": [{…}],         │
│   "tools": [{…}],     │                   │   "stream": true          │
│   "stream": true      │                   │ }                         │
│ }                     │                   └──────────────────────────┘
└──────────────────────┘
```

**关键转换点：**

| Responses API | Chat Completions API | 说明 |
|---|---|---|
| `instructions` | `messages[0].role = "system"` | 系统指令 → system message |
| `input[].type = "message"` | `messages[].role/content` | 消息内容提取 |
| `input[].content[].type = "input_text"` | `messages[].content` (string) | 多部分内容合并 |
| `input[].content[].type = "input_image"` | `messages[].content[].type = "image_url"` | 图片格式转换 |
| `input[].type = "function_call"` | `messages[].tool_calls[]` | 附加到上一条 assistant 消息 |
| `input[].type = "function_call_output"` | `messages[].role = "tool"` | 工具结果 |
| `tools[].name` (顶层) | `tools[].function.name` (嵌套) | 工具定义格式 |
| `max_output_tokens` | `max_tokens` | 参数名映射 |
| `role = "developer"` | `role = "system"` | 角色映射 |

### 消息规范化

`normalize_messages()` 确保转换后的消息列表符合 Chat API 要求：

1. **系统消息合并**：多条 system 消息合并为一条，放在最前面
2. **连续同角色合并**：连续的相同 role 纯文本消息合并（用 `\n\n` 连接）
3. **首消息约束**：确保第一条非 system 消息是 user（必要时插入占位符）
4. **工具消息保留**：`tool` role 和带 `tool_calls` 的消息结构完整保留

### 响应转换流程（LLM → Codex）

Chat Completions 的流式响应（`data: {...}` SSE 行）被实时转换为 Responses API 的完整事件生命周期：

```
Chat Completions SSE                     Responses API SSE 事件序列
──────────────────                       ────────────────────────────

delta.reasoning_content ──────────►  1. response.created
                                     2. response.output_item.added     (type: "reasoning")
                                     3. response.reasoning_summary_part.added
                                     4. response.reasoning_summary_text.delta  ×N
                                     5. response.output_item.done      (type: "reasoning")

delta.content ────────────────────►  6. response.output_item.added     (type: "message")
                                     7. response.content_part.added
                                     8. response.output_text.delta     ×N
                                     9. response.output_item.done      (type: "message")

delta.tool_calls ─────────────────►  10. response.output_item.added    (type: "function_call")
                                     11. response.function_call_arguments.delta  ×N
                                     12. response.output_item.done     (type: "function_call")

data: [DONE] ─────────────────────►  13. response.completed
```

### 思维链处理细节

代理处理两种思维链格式的流程：

```
                                  ┌─────────────────────┐
                                  │  delta 到达          │
                                  └─────────┬───────────┘
                                            │
                              ┌─────────────┴─────────────┐
                              │ 有 reasoning_content 字段？  │
                              └─────────┬──────┬──────────┘
                                   是   │      │   否
                                        │      │
                                        ▼      ▼
                              ┌──────────┐  ┌──────────────────┐
                              │ 直接作为   │  │ 有 content 字段？   │
                              │ reasoning │  └────┬────────┬────┘
                              └──────────┘       │        │
                                            是   │        │ 否
                                                 ▼        ▼
                                     ┌────────────────┐  (跳过)
                                     │ parse_think_   │
                                     │ tags() 检测    │
                                     │ <think> 标签   │
                                     └──┬──────────┬──┘
                                   有   │          │  无
                                        ▼          ▼
                               ┌──────────┐  ┌──────────┐
                               │ <think>内  │  │ 作为普通   │
                               │ → reasoning│  │ content  │
                               │ 外 → content│ └──────────┘
                               └──────────┘
```

**`<think>` 标签解析策略：**
- 仅在流的**开头**检测 `<think>` 标签
- 一旦确认不使用 think 标签，后续所有内容直接透传（零开销）
- 使用 8 字节滑动窗口缓冲，确保跨 chunk 边界的 `</think>` 标签被正确识别
- think 块结束后的所有内容归为正常 content（不再搜索新的 `<think>`）

### 思维链 TUI 显示机制

Codex TUI 的 `new_reasoning_summary_block()` 函数有一个重要的显示规则：

```
reasoning 文本格式                           显示行为
────────────────                            ─────────
"**Header**\n\nContent..."          →       主界面可见（transcript_only = false）
"没有 bold 标题的纯文本..."           →       仅在 Ctrl+T 转录中可见（transcript_only = true）
```

因此代理在首个 reasoning delta 前自动注入 `**Thinking**\n\n` 标题，确保思维链在主聊天界面可见。

---

## API 端点

### `POST /v1/responses`

主端点。接收 Responses API 格式请求，转换后调用目标 LLM 的 Chat Completions API，将响应实时转换回 Responses API SSE 格式。

**支持的请求字段：**

| 字段 | 类型 | 说明 |
|------|------|------|
| `model` | string | 模型名称 |
| `instructions` | string | 系统指令 |
| `input` | array/string | 对话历史 |
| `tools` | array | 工具定义 |
| `tool_choice` | string/object | 工具选择策略 |
| `stream` | boolean | 是否流式（默认 true） |
| `temperature` | float | 温度参数 |
| `max_output_tokens` | int | 最大输出 token（映射为 max_tokens） |
| `top_p` | float | Top-p 采样 |
| `frequency_penalty` | float | 频率惩罚 |
| `presence_penalty` | float | 存在惩罚 |
| `stop` | array | 停止序列 |

### `POST /v1/chat/completions`

透明代理。直接转发 Chat Completions 请求到目标 API，不做格式转换。

### `GET /v1/models`

透明代理。转发模型列表请求到目标 API。

### `GET /health`

健康检查端点，返回代理状态和支持的功能列表。

---

## 配置选项

### 代理配置（`api_proxy.py` 顶部）

```python
# 目标 API 地址（优先读取环境变量 TARGET_API_BASE）
TARGET_API_BASE = os.environ.get("TARGET_API_BASE", "http://localhost:11434/v1")

# 工具转发模式
FORWARD_TOOLS = True       # True: 转发工具定义到目标 API
                           # False: 将工具描述合并到 system prompt

# 调试选项
DEBUG_FULL_REQUEST = True  # 打印请求摘要到控制台
DEBUG_DUMP_FILE = "/tmp/codex_proxy_last_request.json"  # 保存转换后的请求 JSON
```

### Codex CLI 配置（`~/.codex/config.toml`）

```toml
[profiles.my_profile]
model = "your-model"
model_provider = "my_provider"

# 思维链相关（关键配置！）
model_supports_reasoning_summaries = true   # 强制启用 reasoning 事件处理
model_reasoning_summary = "detailed"         # 详细显示思维链
model_reasoning_effort = "high"              # 推理努力程度
```

> **⚠️ 重要**：对于非 OpenAI 模型，`model_supports_reasoning_summaries = true` 是显示思维链的**必要条件**。没有这个配置，即使后端返回了 reasoning 内容，Codex TUI 也不会显示。

---

## 支持的模型/后端

理论上支持任何提供 OpenAI 兼容 Chat Completions API 的后端：

| 后端 | reasoning_content | `<think>` 标签 | Function Calling | 测试状态 |
|------|:-:|:-:|:-:|------|
| GLM-4 / GLM-5 | ✅ | — | ✅ | 已验证 |
| DeepSeek-R1 | ✅ | — | ✅ | 理论支持 |
| QwQ / Qwen | — | ✅ | ✅ | 理论支持 |
| Ollama | — | 部分 | 部分 | 理论支持 |
| vLLM | — | 部分 | ✅ | 理论支持 |
| LM Studio | — | — | 部分 | 理论支持 |

---

## 不支持的工具类型降级策略

当 `FORWARD_TOOLS = False` 时，代理对不支持 function calling 的模型使用以下降级策略：

1. **工具定义** → 转换为结构化文本描述，合并到 system prompt
2. **assistant 的 tool_calls** → 转换为 `[Tool Call: name(args)]` 文本
3. **tool 结果消息** → 转换为 `[Tool Result for call_id]: content` 的 user 消息

---

## 调试

### 控制台日志

启动代理后，每次请求会打印摘要：

```
============================================================
[REQUEST] Responses API request received
[REQUEST] Model: coding-glm-5
[REQUEST] Stream: True
[REQUEST] Has tools: True
[REQUEST] Tool types: ['function', 'function']
[REQUEST] Tool names: ['shell', 'apply_patch']...
[REQUEST] Has instructions: True
[REQUEST] Input item types: ['message', 'function_call', 'function_call_output']
============================================================
[CONVERTED] {"model": "coding-glm-5", "stream": true, "message_count": 5, ...}
[STREAM] delta keys=['role', 'reasoning_content'] finish=None raw={"role": "assistant", "reasoning_content": "用户"}
[STREAM] delta keys=['reasoning_content'] finish=None raw={"reasoning_content": "想要"}
```

### 请求转储

设置 `DEBUG_DUMP_FILE` 后，每次转换后的 Chat Completions 请求会保存为 JSON 文件：

```bash
cat /tmp/codex_proxy_last_request.json | jq .
```

---

## 已知限制

1. **无状态代理**：不维护会话状态，`previous_response_id` 字段被忽略（Codex 自行管理历史）
2. **单次流**：不支持 websocket 模式，仅支持 HTTP SSE 流
3. **模型元数据警告**：Codex 会显示 "Model metadata not found" 警告，这是正常的，不影响功能
4. **图片输出**：不支持模型生成图片的场景
5. **并发限制**：使用 Flask 内置服务器，高并发场景建议用 gunicorn 部署

---

## 部署建议

### 生产环境

```bash
pip install gunicorn
gunicorn -w 4 -b 0.0.0.0:8080 --timeout 120 api_proxy:app
```

### Docker

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY api_proxy.py .
RUN pip install flask requests
EXPOSE 8080
CMD ["python", "api_proxy.py"]
```

---

## 许可证

MIT License

---

## 致谢

本项目基于对 [OpenAI Codex CLI](https://github.com/openai/codex) 源码的深入分析而开发，特别是对以下关键组件的理解：

- `codex-rs/codex-api/src/sse/responses.rs` — SSE 事件解析
- `codex-rs/core/src/codex.rs` — 事件状态机（`active_item` 生命周期）
- `codex-rs/tui/src/history_cell.rs` — `ReasoningSummaryCell` 的 `transcript_only` 逻辑
- `codex-rs/core/src/models_manager/model_info.rs` — `model_supports_reasoning_summaries` 配置覆盖