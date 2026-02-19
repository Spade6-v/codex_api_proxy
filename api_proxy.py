#!/usr/bin/env python3
"""
Responses API to Chat Completions API 代理转换器
将 Codex 的 Responses API 请求转换为 Chat Completions 格式
支持完整的 SSE 事件流转换，包括思维链(reasoning)和工具调用(function_call)
"""

import json
import os
import time
import uuid
import sys
import traceback
from flask import Flask, request, Response
import requests

app = Flask(__name__)

# 目标 API 配置（优先使用环境变量）
TARGET_API_BASE = os.environ.get("TARGET_API_BASE", "http://localhost:11434/v1")

# 是否记录完整请求体（调试用）
DEBUG_FULL_REQUEST = True

# 是否将工具定义传递给目标 API
# 如果目标模型不支持 function calling，设为 False
# 工具信息会被合并到 system message 中
FORWARD_TOOLS = True

# dump 完整请求到文件（调试用），设为 None 禁用
DEBUG_DUMP_FILE = "/tmp/codex_proxy_last_request.json"


def convert_responses_tools_to_chat(responses_tools):
    """
    将 Responses API 格式的 tools 转换为 Chat Completions 格式。
    
    Responses API tool 格式 (name/description/parameters 在顶层):
      {"type": "function", "name": "shell_command", "description": "...", "parameters": {...}}
    
    Chat Completions API tool 格式 (嵌套在 function 下):
      {"type": "function", "function": {"name": "shell_command", "description": "...", "parameters": {...}}}
    
    特殊类型 local_shell, web_search, custom 会被过滤掉（Chat API 不支持）。
    """
    chat_tools = []
    for tool in responses_tools:
        if not isinstance(tool, dict):
            continue
        
        tool_type = tool.get('type', '')
        
        # 跳过 Chat Completions API 不支持的特殊工具类型
        if tool_type in ('local_shell', 'web_search', 'custom'):
            print(f"[DEBUG] Skipping unsupported tool type: {tool_type}")
            continue
        
        if tool_type == 'function':
            # 检查是否已经是 Chat Completions 格式（有 function 子对象）
            if 'function' in tool and isinstance(tool['function'], dict):
                # 已经是 Chat Completions 格式
                chat_tools.append(tool)
            else:
                # Responses API 格式: name/description/parameters 在顶层
                func_def = {}
                if 'name' in tool:
                    func_def['name'] = tool['name']
                if 'description' in tool:
                    func_def['description'] = tool['description']
                if 'parameters' in tool:
                    func_def['parameters'] = tool['parameters']
                
                if func_def.get('name'):
                    chat_tools.append({
                        'type': 'function',
                        'function': func_def
                    })
        else:
            # 未知类型，尝试作为 function 处理
            if 'name' in tool:
                func_def = {
                    'name': tool['name'],
                }
                if 'description' in tool:
                    func_def['description'] = tool['description']
                if 'parameters' in tool:
                    func_def['parameters'] = tool['parameters']
                chat_tools.append({
                    'type': 'function',
                    'function': func_def
                })
    
    return chat_tools


def convert_responses_to_chat(responses_data):
    """将 Responses API 格式转换为 Chat Completions 格式"""
    messages = []
    
    # 处理 instructions 字段 → system message
    instructions = responses_data.get('instructions', '')
    if instructions:
        messages.append({'role': 'system', 'content': instructions})
    
    # 处理 input 字段
    input_data = responses_data.get('input', [])
    
    if isinstance(input_data, list):
        # 跟踪上一条 assistant 消息以便附加 tool_calls
        last_assistant_msg = None
        
        for item in input_data:
            if isinstance(item, dict):
                item_type = item.get('type', '')
                
                # 处理消息类型
                if item_type == 'message':
                    role = item.get('role', 'user')
                    content = item.get('content', '')
                    
                    if isinstance(content, list):
                        # 处理多部分内容
                        text_parts = []
                        for part in content:
                            if isinstance(part, dict):
                                part_type = part.get('type', '')
                                if part_type == 'input_text':
                                    text_parts.append(part.get('text', ''))
                                elif part_type == 'output_text':
                                    text_parts.append(part.get('text', ''))
                                elif part_type == 'input_image':
                                    image_url = part.get('image_url', '')
                                    if image_url:
                                        messages.append({
                                            'role': role_mapping.get(role, role),
                                            'content': [{
                                                'type': 'image_url',
                                                'image_url': {'url': image_url}
                                            }]
                                        })
                                elif 'text' in part:
                                    text_parts.append(part.get('text', ''))
                            elif isinstance(part, str):
                                text_parts.append(part)
                        
                        if text_parts:
                            content = '\n'.join(text_parts)
                        else:
                            content = ''
                    
                    if not isinstance(content, str):
                        content = str(content)
                    
                    role = role_mapping.get(role, role)
                    if role not in valid_roles:
                        role = 'user'
                    
                    if content:
                        msg = {'role': role, 'content': content}
                        messages.append(msg)
                        if role == 'assistant':
                            last_assistant_msg = msg
                        else:
                            last_assistant_msg = None
                
                # 处理 function_call (Responses API 中的工具调用记录)
                elif item_type == 'function_call':
                    call_id = item.get('call_id', item.get('id', f"call_{uuid.uuid4().hex[:8]}"))
                    name = item.get('name', '')
                    arguments = item.get('arguments', '{}')
                    
                    tool_call_obj = {
                        'id': call_id,
                        'type': 'function',
                        'function': {
                            'name': name,
                            'arguments': arguments
                        }
                    }
                    
                    # 附加到上一条 assistant 消息，或创建新的
                    if last_assistant_msg and last_assistant_msg.get('role') == 'assistant':
                        if 'tool_calls' not in last_assistant_msg:
                            last_assistant_msg['tool_calls'] = []
                        last_assistant_msg['tool_calls'].append(tool_call_obj)
                    else:
                        msg = {
                            'role': 'assistant',
                            'content': None,
                            'tool_calls': [tool_call_obj]
                        }
                        messages.append(msg)
                        last_assistant_msg = msg
                
                # 处理 function_call_output (工具调用结果)
                elif item_type == 'function_call_output':
                    call_id = item.get('call_id', '')
                    output = item.get('output', '')
                    messages.append({
                        'role': 'tool',
                        'tool_call_id': call_id,
                        'content': output if isinstance(output, str) else json.dumps(output)
                    })
                    last_assistant_msg = None
                
                # 兼容旧格式
                elif 'role' in item and 'content' in item:
                    role = item['role']
                    content = item['content']
                    role = role_mapping.get(role, role)
                    if role not in valid_roles:
                        role = 'user'
                    if content:
                        msg = {'role': role, 'content': content}
                        messages.append(msg)
                        last_assistant_msg = msg if role == 'assistant' else None
    
    elif isinstance(input_data, str):
        messages.append({'role': 'user', 'content': input_data})
    
    # 如果没有消息，添加一个默认消息
    if not messages:
        print("[WARN] No messages found, adding default message")
        messages.append({'role': 'user', 'content': 'Hello'})
    
    # 构建 Chat Completions 请求
    chat_request = {
        'model': responses_data.get('model', 'coding-glm-5'),
        'messages': messages,
        'stream': responses_data.get('stream', True),
    }
    
    # 复制兼容的参数
    param_mapping = {
        'temperature': 'temperature',
        'max_tokens': 'max_tokens',
        'max_output_tokens': 'max_tokens',  # Responses API 用 max_output_tokens
        'top_p': 'top_p',
        'frequency_penalty': 'frequency_penalty',
        'presence_penalty': 'presence_penalty',
        'stop': 'stop',
    }
    for resp_key, chat_key in param_mapping.items():
        if resp_key in responses_data and chat_key not in chat_request:
            chat_request[chat_key] = responses_data[resp_key]
    
    # 处理 tools 参数
    if FORWARD_TOOLS and 'tools' in responses_data and responses_data['tools']:
        chat_tools = convert_responses_tools_to_chat(responses_data['tools'])
        if chat_tools:
            chat_request['tools'] = chat_tools
        # 处理 tool_choice
        if 'tool_choice' in responses_data:
            chat_request['tool_choice'] = responses_data['tool_choice']
    elif not FORWARD_TOOLS:
        # 不转发 tools 时，将工具描述合并到 system message，
        # 并清理掉 tool_calls / tool role 消息（API 不支持）
        tool_desc = build_tools_system_prompt(responses_data.get('tools', []))
        if tool_desc:
            # 在第一条 system message 后插入工具描述
            inserted = False
            for i, msg in enumerate(messages):
                if msg['role'] == 'system':
                    messages[i]['content'] += '\n\n' + tool_desc
                    inserted = True
                    break
            if not inserted:
                messages.insert(0, {'role': 'system', 'content': tool_desc})
        
        # 清理不支持的消息类型
        clean_messages = []
        for msg in messages:
            role = msg.get('role', '')
            if role == 'tool':
                # 将 tool 结果转为 user 消息
                tool_call_id = msg.get('tool_call_id', '')
                content = msg.get('content', '')
                clean_messages.append({
                    'role': 'user',
                    'content': f"[Tool Result for {tool_call_id}]: {content}"
                })
            elif 'tool_calls' in msg:
                # assistant 带 tool_calls 时，转为普通 assistant 消息
                tc_text_parts = []
                for tc in msg['tool_calls']:
                    func = tc.get('function', {})
                    tc_text_parts.append(
                        f"[Tool Call: {func.get('name', '')}({func.get('arguments', '')})]"
                    )
                content = msg.get('content', '') or ''
                if tc_text_parts:
                    content = content + '\n' + '\n'.join(tc_text_parts) if content else '\n'.join(tc_text_parts)
                clean_messages.append({
                    'role': 'assistant',
                    'content': content
                })
            else:
                clean_messages.append(msg)
        
        chat_request['messages'] = clean_messages
    
    # 规范化消息顺序：合并多个 system、合并连续同 role
    chat_request['messages'] = normalize_messages(chat_request['messages'])
    
    # dump 请求到文件用于调试
    if DEBUG_DUMP_FILE:
        try:
            with open(DEBUG_DUMP_FILE, 'w') as f:
                json.dump(chat_request, f, ensure_ascii=False, indent=2)
            print(f"[DEBUG] Request dumped to {DEBUG_DUMP_FILE}")
        except Exception as e:
            print(f"[DEBUG] Failed to dump request: {e}")
    
    return chat_request


def normalize_messages(messages):
    """
    规范化消息列表，确保符合 Chat API 要求：
    1. 所有 system 消息合并为一条放在最前面
    2. 连续相同 role 的纯文本消息合并为一条
    3. 保留 tool role 和 tool_calls 结构不变
    """
    if not messages:
        return messages
    
    # 第一步：提取并合并所有 system 消息
    system_parts = []
    non_system = []
    for msg in messages:
        if msg.get('role') == 'system':
            content = msg.get('content', '')
            if content:
                system_parts.append(content)
        else:
            non_system.append(msg)
    
    # 第二步：合并连续相同 role 的纯文本消息（保留 tool/tool_calls 不动）
    merged = []
    for msg in non_system:
        role = msg.get('role', 'user')
        has_tool_calls = 'tool_calls' in msg
        is_tool_role = role == 'tool'
        content = msg.get('content', '')
        
        # tool role 或带 tool_calls 的消息直接保留
        if is_tool_role or has_tool_calls:
            merged.append(msg)
            continue
        
        # 空消息跳过
        if not content:
            continue
        
        # 合并连续同 role 的纯文本消息
        if (merged
                and merged[-1].get('role') == role
                and 'tool_calls' not in merged[-1]
                and merged[-1].get('role') != 'tool'):
            merged[-1]['content'] += '\n\n' + content
        else:
            merged.append({'role': role, 'content': content})
    
    # 第三步：确保第一条非 system 消息是 user
    if merged and merged[0].get('role') not in ('user', 'tool'):
        merged.insert(0, {'role': 'user', 'content': '(continue)'})
    
    # 组装最终消息列表
    result = []
    if system_parts:
        result.append({'role': 'system', 'content': '\n\n'.join(system_parts)})
    result.extend(merged)
    
    return result


def build_tools_system_prompt(tools):
    """将工具列表转换为文本描述，合并到 system prompt 中"""
    if not tools:
        return ''
    
    lines = ['# Available Tools', '']
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = tool.get('type', '')
        name = tool.get('name', '')
        description = tool.get('description', '')
        
        if tool_type in ('local_shell', 'web_search', 'custom'):
            continue
        
        if name:
            lines.append(f'## {name}')
            if description:
                lines.append(description)
            
            params = tool.get('parameters', {})
            if params and isinstance(params, dict):
                props = params.get('properties', {})
                required = params.get('required', [])
                if props:
                    lines.append('Parameters:')
                    for pname, pdef in props.items():
                        req_mark = ' (required)' if pname in required else ' (optional)'
                        pdesc = pdef.get('description', '') if isinstance(pdef, dict) else ''
                        ptype = pdef.get('type', 'string') if isinstance(pdef, dict) else 'string'
                        lines.append(f'  - {pname}: {ptype}{req_mark} - {pdesc}')
            lines.append('')
    
    return '\n'.join(lines) if len(lines) > 2 else ''


def parse_think_tags(state, raw_content):
    """
    解析流式 content 中的 <think>...</think> 标签。
    
    策略：只在开头检测 <think>，一旦确认不使用 think 标签就直接透传。
    
    state 字段：
    - _think_mode: None=未确定, True=使用think标签, False=不使用
    - _in_think: 当前是否在 <think> 块内
    - _think_buf: 缓冲区
    
    返回 (reasoning_content, normal_content)
    """
    # 初始化状态
    if '_think_mode' not in state:
        state['_think_mode'] = None  # 未确定
        state['_in_think'] = False
        state['_think_buf'] = ''
    
    # 如果已确定不使用 think 标签，直接透传
    if state['_think_mode'] is False:
        return '', raw_content
    
    reasoning = ''
    content = ''
    
    # 把缓冲区和新内容合并处理
    text = state['_think_buf'] + raw_content
    state['_think_buf'] = ''
    
    # 首次检测：检查开头是否有 <think>
    if state['_think_mode'] is None:
        # 累积足够的文本来判断
        if len(text) < 7:
            # 还不够判断，继续缓冲
            state['_think_buf'] = text
            return '', ''
        
        stripped = text.lstrip()
        if stripped.startswith('<think>'):
            state['_think_mode'] = True
            state['_in_think'] = True
            # 跳过 <think> 标签和它之前的空白
            idx = text.find('<think>')
            text = text[idx + 7:]
        else:
            # 不使用 think 标签，直接透传所有内容
            state['_think_mode'] = False
            return '', text
    
    # 使用 think 标签的解析逻辑
    while text:
        if state['_in_think']:
            end_idx = text.find('</think>')
            if end_idx != -1:
                reasoning += text[:end_idx]
                text = text[end_idx + 8:]
                state['_in_think'] = False
            else:
                if len(text) > 8:
                    reasoning += text[:-8]
                    state['_think_buf'] = text[-8:]
                else:
                    state['_think_buf'] = text
                text = ''
        else:
            # think 块结束后的内容都是正常内容，不再找新的 <think>
            content += text
            text = ''
    
    return reasoning, content


# Role 映射表
role_mapping = {
    'developer': 'system',
}

valid_roles = ['system', 'user', 'assistant', 'tool']


def convert_chat_stream_to_responses(chat_stream, model):
    """
    将 Chat Completions 流式响应转换为 Responses API 格式
    支持思维链(reasoning_content)和工具调用(function_call)
    """
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    message_item_id = f"msg_{uuid.uuid4().hex[:24]}"
    
    # 状态跟踪
    state = {
        'response_created': False,
        'reasoning_item_added': False,
        'message_item_added': False,
        'message_content_added': False,
        'output_index': 0,
        'content_index': 0,
        'total_text': '',
        'total_reasoning': '',
        'tool_calls': {},
        'input_tokens': 0,
        'output_tokens': 0,
        'reasoning_tokens': 0,
        'total_tokens': 0,
    }
    
    try:
        for line in chat_stream:
            if not line:
                continue
                
            line_text = line.decode('utf-8') if isinstance(line, bytes) else line
            line_text = line_text.strip()
            
            if not line_text:
                continue
            
            if line_text.startswith('data: '):
                data_str = line_text[6:].strip()
                
                if data_str == '[DONE]':
                    yield from send_final_events(state, response_id, message_item_id)
                    return
                
                try:
                    data = json.loads(data_str)
                except json.JSONDecodeError as e:
                    print(f"[WARN] JSON decode error: {e}, data: {data_str[:200]}")
                    continue
                
                # 处理 usage 信息
                if 'usage' in data and data['usage']:
                    usage = data['usage']
                    if usage:
                        state['input_tokens'] = usage.get('prompt_tokens', 0) or 0
                        state['output_tokens'] = usage.get('completion_tokens', 0) or 0
                        state['total_tokens'] = usage.get('total_tokens', 0) or 0
                        if 'completion_tokens_details' in usage and usage['completion_tokens_details']:
                            details = usage['completion_tokens_details']
                            state['reasoning_tokens'] = details.get('reasoning_tokens', 0) or 0
                
                if 'choices' not in data or len(data['choices']) == 0:
                    continue
                
                delta = data['choices'][0].get('delta', {})
                finish_reason = data['choices'][0].get('finish_reason')
                
                # 记录前几个 delta 用于调试
                if not state.get('_debug_count'):
                    state['_debug_count'] = 0
                if state['_debug_count'] < 5:
                    print(f"[STREAM] delta keys={list(delta.keys())} finish={finish_reason} raw={json.dumps(delta, ensure_ascii=False)[:200]}")
                    state['_debug_count'] += 1
                
                if not delta and not finish_reason:
                    continue
                
                # 提取内容
                reasoning_content = delta.get('reasoning_content', '') or delta.get('reasoning', '') or ''
                raw_content = delta.get('content', '') or ''
                tool_calls_delta = delta.get('tool_calls', []) or []
                
                # 解析 <think> 标签：某些模型把思维链放在 content 的 <think>...</think> 中
                content = raw_content
                if raw_content and not reasoning_content:
                    reasoning_content, content = parse_think_tags(state, raw_content)
                
                # 首次有任何内容时发送 response.created
                if not state['response_created'] and (reasoning_content or content or tool_calls_delta):
                    yield from send_response_created(response_id, model)
                    state['response_created'] = True
                
                # 处理思维链内容
                if reasoning_content:
                    yield from handle_reasoning_content(state, reasoning_content)
                
                # 处理工具调用（先完成 reasoning item）
                if tool_calls_delta:
                    yield from finish_reasoning_item(state)
                    yield from handle_tool_calls(state, tool_calls_delta)
                
                # 处理正常内容（先完成 reasoning item）
                if content:
                    yield from finish_reasoning_item(state)
                    yield from handle_content(state, content, message_item_id)
                
                # 处理 finish_reason
                if finish_reason:
                    yield from handle_finish_reason(state, finish_reason, message_item_id)
        
        # 如果流正常结束但没有收到 [DONE]，也要发送 completed
        if state['response_created']:
            yield from send_final_events(state, response_id, message_item_id)
        else:
            # 没有任何内容，发送空的 completed
            yield from send_response_created(response_id, model)
            yield from send_final_events(state, response_id, message_item_id)
    
    except Exception as e:
        print(f"[ERROR] Stream processing error: {e}")
        traceback.print_exc()
        # 尝试发送 completed 以免 Codex 挂起
        if not state.get('completed_sent'):
            try:
                yield from send_final_events(state, response_id, message_item_id)
            except Exception:
                pass


def send_response_created(response_id, model):
    """发送 response.created 事件"""
    created_event = {
        "type": "response.created",
        "response": {
            "id": response_id,
            "object": "response",
            "status": "in_progress",
            "model": model,
            "output": []
        }
    }
    yield f"event: response.created\ndata: {json.dumps(created_event)}\n\n"


def handle_reasoning_content(state, reasoning_content):
    """处理思维链内容"""
    if not state['reasoning_item_added']:
        # 先发送 reasoning output_item.added
        reasoning_item_id = f"rs_{uuid.uuid4().hex[:24]}"
        state['_reasoning_item_id'] = reasoning_item_id
        item_added_event = {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "id": reasoning_item_id,
                "type": "reasoning",
                "summary": [],
                "status": "in_progress"
            }
        }
        yield f"event: response.output_item.added\ndata: {json.dumps(item_added_event)}\n\n"
        
        # 再发送 reasoning_summary_part.added
        reasoning_added_event = {
            "type": "response.reasoning_summary_part.added",
            "output_index": 0,
            "summary_index": 0,
            "part": {
                "type": "summary_text",
                "text": ""
            }
        }
        yield f"event: response.reasoning_summary_part.added\ndata: {json.dumps(reasoning_added_event)}\n\n"
        state['reasoning_item_added'] = True
    
    # 首个 reasoning delta 前添加 bold 标题，
    # 否则 TUI 的 new_reasoning_summary_block 会将其设为 transcript_only=true（不可见）
    if not state.get('reasoning_header_sent'):
        state['reasoning_header_sent'] = True
        header = "**Thinking**\n\n"
        header_event = {
            "type": "response.reasoning_summary_text.delta",
            "output_index": 0,
            "summary_index": 0,
            "delta": header
        }
        yield f"event: response.reasoning_summary_text.delta\ndata: {json.dumps(header_event)}\n\n"
        state['total_reasoning'] += header
    
    reasoning_event = {
        "type": "response.reasoning_summary_text.delta",
        "output_index": 0,
        "summary_index": 0,
        "delta": reasoning_content
    }
    yield f"event: response.reasoning_summary_text.delta\ndata: {json.dumps(reasoning_event)}\n\n"
    state['total_reasoning'] += reasoning_content


def finish_reasoning_item(state):
    """完成 reasoning item，发送 output_item.done"""
    if state['reasoning_item_added'] and not state.get('reasoning_item_done'):
        state['reasoning_item_done'] = True
        reasoning_item_id = state.get('_reasoning_item_id', '')
        # 发送 reasoning output_item.done（包含完整的 summary text）
        item_done_event = {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": reasoning_item_id,
                "type": "reasoning",
                "summary": [
                    {"type": "summary_text", "text": state['total_reasoning']}
                ] if state['total_reasoning'] else [],
                "status": "completed"
            }
        }
        yield f"event: response.output_item.done\ndata: {json.dumps(item_done_event)}\n\n"


def handle_tool_calls(state, tool_calls_delta):
    """处理工具调用增量"""
    for tool_call in tool_calls_delta:
        index = tool_call.get('index', 0)
        call_id = tool_call.get('id', '')
        function = tool_call.get('function', {})
        name = function.get('name', '')
        arguments = function.get('arguments', '')
        
        if index not in state['tool_calls']:
            tc_id = call_id or f"call_{uuid.uuid4().hex[:24]}"
            state['tool_calls'][index] = {
                'id': tc_id,
                'name': name,
                'arguments': ''
            }
            
            # 计算 output_index
            out_idx = index
            if state['reasoning_item_added']:
                out_idx += 1
            
            fc_event = {
                "type": "response.output_item.added",
                "output_index": out_idx,
                "item": {
                    "id": tc_id,
                    "type": "function_call",
                    "call_id": tc_id,
                    "name": name,
                    "arguments": "",
                    "status": "in_progress"
                }
            }
            yield f"event: response.output_item.added\ndata: {json.dumps(fc_event)}\n\n"
        
        if arguments:
            state['tool_calls'][index]['arguments'] += arguments
            tc_id = state['tool_calls'][index]['id']
            
            out_idx = index
            if state['reasoning_item_added']:
                out_idx += 1
            
            args_event = {
                "type": "response.function_call_arguments.delta",
                "output_index": out_idx,
                "call_id": tc_id,
                "delta": arguments
            }
            yield f"event: response.function_call_arguments.delta\ndata: {json.dumps(args_event)}\n\n"


def handle_content(state, content, message_item_id):
    """处理正常内容"""
    if not state['message_item_added']:
        # 计算 output_index
        out_idx = 0
        if state['reasoning_item_added']:
            out_idx += 1
        out_idx += len(state['tool_calls'])
        state['output_index'] = out_idx
        
        item_added_event = {
            "type": "response.output_item.added",
            "output_index": out_idx,
            "item": {
                "id": message_item_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "status": "in_progress"
            }
        }
        yield f"event: response.output_item.added\ndata: {json.dumps(item_added_event)}\n\n"
        state['message_item_added'] = True
        
        content_added_event = {
            "type": "response.content_part.added",
            "output_index": out_idx,
            "content_index": 0,
            "part": {
                "type": "output_text",
                "text": ""
            }
        }
        yield f"event: response.content_part.added\ndata: {json.dumps(content_added_event)}\n\n"
    
    response_event = {
        "type": "response.output_text.delta",
        "output_index": state['output_index'],
        "content_index": 0,
        "delta": content
    }
    yield f"event: response.output_text.delta\ndata: {json.dumps(response_event)}\n\n"
    state['total_text'] += content


def handle_finish_reason(state, finish_reason, message_item_id):
    """处理完成原因"""
    if state['message_item_added']:
        item_done_event = {
            "type": "response.output_item.done",
            "output_index": state['output_index'],
            "item": {
                "id": message_item_id,
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": state['total_text']
                    }
                ],
                "status": "completed"
            }
        }
        yield f"event: response.output_item.done\ndata: {json.dumps(item_done_event)}\n\n"


def send_final_events(state, response_id, message_item_id):
    """发送最终事件"""
    # 刷新 think 标签缓冲区中的残留内容
    think_buf = state.get('_think_buf', '')
    if think_buf:
        state['_think_buf'] = ''
        if state.get('_in_think'):
            # 缓冲区里的内容属于 reasoning
            state['total_reasoning'] += think_buf
            state['_in_think'] = False
        else:
            # 缓冲区里的内容属于 normal content
            state['total_text'] += think_buf
    
    # 确保 reasoning item 已完成（如果只有 reasoning 没有后续 content/tool_call）
    yield from finish_reasoning_item(state)
    
    # output_text.done
    if state['total_text']:
        done_text_event = {
            "type": "response.output_text.done",
            "output_index": state['output_index'],
            "content_index": 0,
            "text": state['total_text']
        }
        yield f"event: response.output_text.done\ndata: {json.dumps(done_text_event)}\n\n"
    
    # reasoning_summary_text.done
    if state['total_reasoning']:
        reasoning_done_event = {
            "type": "response.reasoning_summary_text.done",
            "output_index": 0,
            "summary_index": 0,
            "text": state['total_reasoning']
        }
        yield f"event: response.reasoning_summary_text.done\ndata: {json.dumps(reasoning_done_event)}\n\n"
    
    # 工具调用完成事件
    for index, tool_call in state['tool_calls'].items():
        out_idx = index
        if state['reasoning_item_added']:
            out_idx += 1
        
        tool_done_event = {
            "type": "response.output_item.done",
            "output_index": out_idx,
            "item": {
                "id": tool_call['id'],
                "type": "function_call",
                "call_id": tool_call['id'],
                "name": tool_call['name'],
                "arguments": tool_call['arguments'],
                "status": "completed"
            }
        }
        yield f"event: response.output_item.done\ndata: {json.dumps(tool_done_event)}\n\n"
    
    # 构建 output 数组
    output = []
    
    if state['total_reasoning']:
        output.append({
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": state['total_reasoning']}]
        })
    
    for index, tool_call in sorted(state['tool_calls'].items()):
        output.append({
            "type": "function_call",
            "id": tool_call['id'],
            "call_id": tool_call['id'],
            "name": tool_call['name'],
            "arguments": tool_call['arguments']
        })
    
    if state['total_text']:
        output.append({
            "type": "message",
            "id": message_item_id,
            "role": "assistant",
            "content": [{"type": "output_text", "text": state['total_text']}],
            "status": "completed"
        })
    
    # response.completed
    completed_event = {
        "type": "response.completed",
        "response": {
            "id": response_id,
            "object": "response",
            "status": "completed",
            "output": output
        }
    }
    
    if state['total_tokens'] > 0:
        completed_event["response"]["usage"] = {
            "input_tokens": state['input_tokens'],
            "output_tokens": state['output_tokens'],
            "output_tokens_details": {"reasoning_tokens": state['reasoning_tokens']},
            "total_tokens": state['total_tokens']
        }
    
    yield f"event: response.completed\ndata: {json.dumps(completed_event)}\n\n"
    state['completed_sent'] = True


def convert_chat_response_to_responses(chat_response, model):
    """将 Chat Completions 非流式响应转换为 Responses API 格式"""
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    
    if 'choices' in chat_response and len(chat_response['choices']) > 0:
        choice = chat_response['choices'][0]
        message = choice.get('message', {})
        content = message.get('content', '')
        tool_calls = message.get('tool_calls', []) or []
        
        output = []
        
        reasoning_content = message.get('reasoning_content', '')
        if reasoning_content:
            output.append({
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": reasoning_content}]
            })
        
        for tool_call in tool_calls:
            tc_id = tool_call.get('id', '')
            output.append({
                "type": "function_call",
                "id": tc_id,
                "call_id": tc_id,
                "name": tool_call.get('function', {}).get('name', ''),
                "arguments": tool_call.get('function', {}).get('arguments', '')
            })
        
        if content:
            output.append({
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": content}]
            })
        
        response = {
            "id": response_id,
            "object": "response",
            "created": int(time.time()),
            "model": model,
            "output": output,
            "status": "completed"
        }
        
        if 'usage' in chat_response:
            usage = chat_response['usage']
            response["usage"] = {
                "input_tokens": usage.get('prompt_tokens', 0),
                "output_tokens": usage.get('completion_tokens', 0),
                "total_tokens": usage.get('total_tokens', 0)
            }
        
        return response
    
    return chat_response


@app.route('/v1/responses', methods=['POST', 'OPTIONS'])
def handle_responses():
    """处理 Responses API 请求"""
    
    if request.method == 'OPTIONS':
        return '', 204, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type, Authorization'
        }
    
    try:
        responses_data = request.get_json()
        if not responses_data:
            return json.dumps({'error': 'Invalid JSON'}), 400
        
        # 记录完整请求用于调试
        if DEBUG_FULL_REQUEST:
            print(f"\n{'='*60}")
            print(f"[REQUEST] Responses API request received")
            print(f"[REQUEST] Model: {responses_data.get('model')}")
            print(f"[REQUEST] Stream: {responses_data.get('stream')}")
            print(f"[REQUEST] Has tools: {'tools' in responses_data}")
            if 'tools' in responses_data:
                tool_types = [t.get('type', '?') for t in responses_data.get('tools', []) if isinstance(t, dict)]
                tool_names = [t.get('name', '?') for t in responses_data.get('tools', []) if isinstance(t, dict)]
                print(f"[REQUEST] Tool types: {tool_types}")
                print(f"[REQUEST] Tool names: {tool_names[:10]}...")
            print(f"[REQUEST] Has instructions: {'instructions' in responses_data}")
            print(f"[REQUEST] Has previous_response_id: {'previous_response_id' in responses_data}")
            input_items = responses_data.get('input', [])
            if isinstance(input_items, list):
                input_types = [i.get('type', '?') for i in input_items if isinstance(i, dict)]
                print(f"[REQUEST] Input item types: {input_types}")
            print(f"{'='*60}")
        
        # 转换为 Chat Completions 格式
        chat_request = convert_responses_to_chat(responses_data)
        is_stream = chat_request.get('stream', True)
        
        # 记录转换后的请求
        if DEBUG_FULL_REQUEST:
            debug_req = {k: v for k, v in chat_request.items() if k != 'messages'}
            debug_req['message_count'] = len(chat_request.get('messages', []))
            debug_req['message_roles'] = [m.get('role') for m in chat_request.get('messages', [])]
            if 'tools' in debug_req:
                debug_req['tool_count'] = len(debug_req['tools'])
                debug_req['tools'] = f"[{len(chat_request.get('tools', []))} tools]"
            print(f"[CONVERTED] {json.dumps(debug_req, ensure_ascii=False)}")
        
        # 准备请求头
        headers = {'Content-Type': 'application/json'}
        auth = request.headers.get('Authorization')
        if auth:
            headers['Authorization'] = auth
        
        target_url = f"{TARGET_API_BASE}/chat/completions"
        
        if is_stream:
            resp = requests.post(
                target_url,
                json=chat_request,
                headers=headers,
                stream=True,
                timeout=120
            )
            
            if resp.status_code != 200:
                error_msg = resp.text[:500]
                print(f"[ERROR] API returned {resp.status_code}: {error_msg}")
                return json.dumps({'error': f'API error: {error_msg}'}), resp.status_code
            
            def generate():
                yield from convert_chat_stream_to_responses(
                    resp.iter_lines(),
                    chat_request.get('model')
                )
            
            return Response(
                generate(),
                content_type='text/event-stream',
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Cache-Control': 'no-cache',
                    'Connection': 'keep-alive',
                    'X-Accel-Buffering': 'no'
                }
            )
        else:
            resp = requests.post(
                target_url,
                json=chat_request,
                headers=headers,
                timeout=120
            )
            
            if resp.status_code != 200:
                return json.dumps({'error': f'API error: {resp.text}'}), resp.status_code
            
            chat_response = resp.json()
            responses_response = convert_chat_response_to_responses(
                chat_response,
                chat_request.get('model')
            )
            
            return json.dumps(responses_response), 200, {
                'Content-Type': 'application/json',
                'Access-Control-Allow-Origin': '*'
            }
    
    except requests.exceptions.Timeout:
        print(f"[ERROR] Request timeout to {TARGET_API_BASE}")
        return json.dumps({'error': 'Request timeout'}), 504
    except requests.exceptions.ConnectionError as e:
        print(f"[ERROR] Connection error: {e}")
        return json.dumps({'error': f'Connection failed: {str(e)}'}), 502
    except requests.exceptions.RequestException as e:
        print(f"[ERROR] Request exception: {e}")
        return json.dumps({'error': f'Request failed: {str(e)}'}), 502
    except Exception as e:
        print(f"[ERROR] Internal error: {e}")
        traceback.print_exc()
        return json.dumps({'error': f'Internal error: {str(e)}'}), 500


@app.route('/v1/chat/completions', methods=['POST', 'OPTIONS'])
def handle_chat_completions():
    """直接代理 Chat Completions 请求"""
    if request.method == 'OPTIONS':
        return '', 204, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type, Authorization'
        }
    
    try:
        chat_request = request.get_json()
        if not chat_request:
            return json.dumps({'error': 'Invalid JSON'}), 400
        
        headers = {'Content-Type': 'application/json'}
        auth = request.headers.get('Authorization')
        if auth:
            headers['Authorization'] = auth
        
        target_url = f"{TARGET_API_BASE}/chat/completions"
        is_stream = chat_request.get('stream', False)
        
        resp = requests.post(
            target_url,
            json=chat_request,
            headers=headers,
            stream=is_stream,
            timeout=120
        )
        
        if resp.status_code != 200:
            return json.dumps({'error': f'API error: {resp.text}'}), resp.status_code
        
        if is_stream:
            def generate():
                for line in resp.iter_lines():
                    if line:
                        yield line + b'\n\n'
            
            return Response(
                generate(),
                content_type='text/event-stream',
                headers={'Access-Control-Allow-Origin': '*', 'Cache-Control': 'no-cache'}
            )
        else:
            return resp.content, resp.status_code, {'Content-Type': 'application/json'}
    except Exception as e:
        return json.dumps({'error': str(e)}), 500


@app.route('/v1/models', methods=['GET'])
def list_models():
    """代理模型列表请求"""
    headers = {}
    auth = request.headers.get('Authorization')
    if auth:
        headers['Authorization'] = auth
    try:
        resp = requests.get(f"{TARGET_API_BASE}/models", headers=headers, timeout=30)
        return resp.content, resp.status_code, {'Content-Type': 'application/json'}
    except Exception as e:
        return json.dumps({'error': str(e)}), 500


@app.route('/health', methods=['GET'])
def health_check():
    """健康检查端点"""
    return json.dumps({
        'status': 'ok',
        'target': TARGET_API_BASE,
        'version': '1.0.0',
        'features': ['responses_api', 'chat_completions', 'streaming', 'reasoning', 'tool_calls']
    }), 200


if __name__ == '__main__':
    print(f"{'='*60}")
    print(f"Codex Responses API Proxy v1.0.0")
    print(f"{'='*60}")
    print(f"Target API: {TARGET_API_BASE}")
    print(f"Proxy listening on: http://localhost:8080")
    print(f"")
    print(f"Features:")
    print(f"  - Responses API <-> Chat Completions API 双向实时转换")
    print(f"  - 思维链(reasoning_content + <think>标签)完整支持")
    print(f"  - 工具调用(function calling)流式传输")
    print(f"  - 多轮对话历史正确转换")
    print(f"  - Token 用量统计(含 reasoning_tokens)")
    print(f"")
    print(f"Endpoints:")
    print(f"  - POST /v1/responses       (Responses API)")
    print(f"  - POST /v1/chat/completions (Chat Completions API)")
    print(f"  - GET  /v1/models          (List models)")
    print(f"  - GET  /health             (Health check)")
    print(f"{'='*60}")
    app.run(host='0.0.0.0', port=8080, debug=False, threaded=True)
