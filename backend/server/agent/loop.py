"""核心 agent loop:流式请求模型 → 收集工具调用 → 执行 → 结果回填 → 循环。

一个 turn = 一次完整的模型流式响应(+ 其工具执行)。
终止条件:模型不再发起工具调用(纯文本回答)即 done;
超过 max_turns 视为失控,发 error 事件。所有事件通过 async generator
yield 给上层(api 层直接转成 SSE 推给客户端)。
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing

from server.agent.context import ToolCall, assistant_message, tool_result_message
from server.agent.events import (
    AgentEvent,
    DoneEvent,
    ErrorEvent,
    TextDeltaEvent,
    ToolEndEvent,
    ToolStartEvent,
)
from server.llm.openai_client import Finish, StreamEvent, TextDelta, ToolCallDelta

# finish_reason == "length" 时模型输出被 max_tokens 截断,流里的工具调用参数
# 可能是不完整的 JSON(甚至“碰巧”能解析)。这类调用一律不执行,统一回填
# 此错误让模型重新发(参考 pi #6285 的教训)。
TRUNCATED_ERROR = (
    "tool call was not executed: the response hit the output token limit, "
    "so its arguments may be truncated; re-issue the tool call"
)


def is_max_turns_error(error: str | None) -> bool:
    """判定错误是否来自 agent_loop 的 max_turns 失控保险丝。"""
    return bool(error and error.startswith("max turns (") and error.endswith(") exceeded"))


def _assemble(calls: dict[int, dict]) -> list[tuple[str, str, str]]:
    """把按 index 累积的流式分片拼成完整调用,返回 (id, name, raw_args) 列表。

    流式协议下,同一次工具调用的 id/name 只在首个分片出现,arguments
    会被切成任意多段陆续到达,所以收集阶段必须按 index 聚合、逐片段拼接。
    """
    result = []
    for index in sorted(calls):
        c = calls[index]
        result.append(
            (c["id"] or f"call_{index}", c["name"] or "", "".join(c["fragments"]))
        )
    return result


def _parse_args(raw: str) -> tuple[dict | None, str | None]:
    """解析工具参数 JSON;返回 (args, problem),两者恰好一个为 None。

    解析失败在这里就地降级为 problem 文本,由调用方决定回填错误
    —— 保证模型给坏参数时循环不中断,它自己能看到报错并重试。
    """
    try:
        args = json.loads(raw)
    except json.JSONDecodeError:
        return None, f"invalid tool arguments JSON: {raw!r}"
    if not isinstance(args, dict):
        return None, f"tool arguments must be a JSON object, got: {raw!r}"
    return args, None


async def _model_events(stream) -> AsyncIterator[StreamEvent]:
    """只预读当前模型流。首段直发,之后只合并上次持锁写 Stream 期间已到达的相邻文本。"""
    queue = asyncio.Queue[StreamEvent](maxsize=64)
    visible = False

    async def read():
        try:
            async with aclosing(stream):
                async for event in stream:
                    await queue.put(event)
                    if not visible and isinstance(event, TextDelta) and event.content.strip():
                        # 已缓冲的 SDK 流和未满的 Queue.put 都可能同步返回,先让写端接手首段。
                        await asyncio.sleep(0)
        finally:
            queue.shutdown()  # 异常也先排空已到达的分片,不往满队列里塞哨兵

    reader = asyncio.create_task(read())
    try:
        while True:
            try:
                event = await queue.get()
            except asyncio.QueueShutDown:
                await reader  # 透传模型错误,此后才能落 assistant 消息和执行工具
                return
            if not visible or not isinstance(event, TextDelta):
                if isinstance(event, TextDelta) and event.content.strip():
                    visible = True
                yield event
                continue
            parts = [event.content]
            while not queue.empty():
                following = queue.get_nowait()
                if not isinstance(following, TextDelta):
                    yield TextDelta("".join(parts))
                    yield following
                    break
                parts.append(following.content)
            else:
                yield TextDelta("".join(parts))
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def agent_loop(
    messages: list,
    client,
    registry,
    max_turns: int = 30,
    tool_execution: str = "parallel",
    on_message=None,
    before_request=None,
) -> AsyncIterator[AgentEvent]:
    """跑完整的工具调用循环,yield AgentEvent 直到 done/error。

    messages 就地累积即完整历史。每条消息定稿(assistant 流结束、tool 批
    整批结束)后先 await on_message 上报,成功才继续推进 —— 上报失败经
    底部 except Exception 收敛为 error 事件,工具不会被执行、模型不再被调用。
    """
    try:
        # 一个 turn = 一次模型流式响应。for 上限是 max_turns 保险丝:
        # 模型若无限要求调工具,循环也能终止。
        for _ in range(max_turns):
            # 每轮请求前先给压缩留入口:回调可就地改写 messages,失败经底部 except 收敛为 error
            if before_request is not None:
                await before_request(messages)
            text_parts: list[str] = []  # 本轮的文本增量累积(拼完整回答用)
            calls: dict[int, dict] = {}  # 本轮工具调用,index → {id, name, fragments}
            finish_reason = None
            finish_total_tokens = None

            # 消费一条完整的模型流。registry.schemas() 把工具定义
            # 转成 OpenAI tools 参数;事件已在 llm 层翻译成统一类型。
            async with aclosing(_model_events(client.stream(messages, registry.schemas()))) as events:
                async for event in events:
                    match event:
                        case TextDelta(content=content):
                            text_parts.append(content)
                            yield TextDeltaEvent(content=content)
                        case ToolCallDelta(index=index, id=id, name=name, args_fragment=frag):
                            slot = calls.setdefault(index, {"id": None, "name": None, "fragments": []})
                            slot["id"] = id or slot["id"]
                            slot["name"] = name or slot["name"]
                            slot["fragments"].append(frag)
                        case Finish(reason=reason, total_tokens=total_tokens):
                            finish_reason = reason
                            finish_total_tokens = total_tokens

            # 流结束:先拼出完整回答文本,再把本轮(连同工具调用)写入历史。
            # 纯空白文本(如模型在 tool_call 前吐出的 "\n\n")按空内容处理,不留空白 assistant 消息。
            raw_content = "".join(text_parts)
            content = raw_content if raw_content.strip() else None
            pending = [
                (id, name, raw, *_parse_args(raw)) for id, name, raw in _assemble(calls)
            ]
            assistant_msg = assistant_message(
                content, [ToolCall(id, name, args or {}) for id, name, _raw, args, _p in pending]
            )
            messages.append(assistant_msg)
            # assistant 先落库、后推进:落库失败时工具还没执行,不留半吊子状态
            if on_message is not None:
                await on_message(assistant_msg, usage_tokens=finish_total_tokens)

            # 没有工具调用 = 模型认为任务完成,发 done 并结束。
            if not pending:
                yield DoneEvent()
                return

            truncated = finish_reason == "length"

            async def _result(call_id, name, args, problem) -> tuple[str, list[dict] | None]:
                """单个调用的结果 (JSON字符串, 可选轻量附件引用);三个失败分支均收敛为 error JSON:
                1. truncated —— 输出被截断,参数不可信,不执行
                2. problem  —— 参数 JSON 解析失败,让模型重发
                3. registry.execute —— 工具内部异常在 registry 层已被兜底"""
                if truncated:
                    return json.dumps({"error": TRUNCATED_ERROR}), None
                if problem:
                    return json.dumps({"error": problem}, ensure_ascii=False), None
                exec_att = getattr(registry, "execute_with_attachments", None)
                if exec_att is not None:
                    return await exec_att(name, args, tool_call_id=call_id)
                return await registry.execute(name, args, tool_call_id=call_id), None

            # 执行模式分流(抄 pi 的整批降级策略):全局 parallel 且批内
            # 无任何 sequential 工具时才并发;否则整批串行。
            # 未知工具名 execution_mode 返回 None,视同 parallel —— 实际不会执行,
            # registry 直接兜底成 error,无副作用。
            run_parallel = tool_execution == "parallel" and not any(
                registry.execution_mode(name) == "sequential" for _, name, *_ in pending
            )

            begin_batch = getattr(registry, "begin_tool_batch", None)
            end_batch = getattr(registry, "end_tool_batch", None)
            if begin_batch is not None:
                begin_batch()
            try:
                if run_parallel:
                    # ToolStart 仍按批内顺序先全部发出(模型视角的“意图”);
                    # ToolEnd 按完成顺序发出;但 tool 消息入历史严格按批内原始顺序
                    # —— OpenAI 要求 assistant 的每个 tool_call 都有对应 tool 消息,
                    # 且部分模型对 tool 消息顺序敏感。
                    for id, name, _raw, args, _problem in pending:
                        yield ToolStartEvent(id=id, name=name, args=args or {})
                    async def _run(index, id, name, args, problem):
                        result, attachments = await _result(id, name, args, problem)
                        return index, id, result, attachments

                    tasks = [
                        asyncio.create_task(_run(i, id, name, args, problem))
                        for i, (id, name, _raw, args, problem) in enumerate(pending)
                    ]
                    results: list[tuple[str, list[dict] | None]] = [("", None)] * len(tasks)
                    try:
                        for fut in asyncio.as_completed(tasks):
                            index, id, result, attachments = await fut
                            results[index] = (result, attachments)
                            yield ToolEndEvent(id=id, result=result, attachments=attachments)
                    finally:
                        # asyncio.as_completed 的 _wait_for_one 被取消时不向子任务传播,
                        # 必须显式取消并等待未完成的工具任务清理完毕,防止孤儿任务继续执行/转后台。
                        unfinished = [t for t in tasks if not t.done()]
                        for t in unfinished:
                            t.cancel()
                        if unfinished:
                            await asyncio.gather(*unfinished, return_exceptions=True)
                    # tool 消息定稿点是整批结束:按批内原始顺序逐条入历史并上报
                    for (id, *_), (result, attachments) in zip(pending, results):
                        result_msg = tool_result_message(id, result, attachments=attachments)
                        messages.append(result_msg)
                        if on_message is not None:
                            await on_message(result_msg, usage_tokens=None)
                else:
                    for id, name, _raw, args, problem in pending:
                        yield ToolStartEvent(id=id, name=name, args=args or {})
                        result, attachments = await _result(id, name, args, problem)
                        yield ToolEndEvent(id=id, result=result, attachments=attachments)
                        result_msg = tool_result_message(id, result, attachments=attachments)
                        messages.append(result_msg)
                        if on_message is not None:
                            await on_message(result_msg, usage_tokens=None)
            finally:
                if end_batch is not None:
                    end_batch()
            # 工具结果已入历史,回到循环顶部发起下一轮模型请求 ——
            # 模型看到结果后或继续调工具,或给出最终回答。

        # 走到这里说明 max_turns 用尽仍在要工具:视为失控,不再无限循环。
        yield ErrorEvent(message=f"max turns ({max_turns}) exceeded")
    # 任何未预期异常(如 llm 流中途断掉)统一转成 error 事件终止流,
    # 上层客户端永远收到结构化终点,而不是断流。
    except Exception as e:
        yield ErrorEvent(message=f"agent loop failed: {e}")
