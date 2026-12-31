"""A2A (Agent-to-Agent) 编排领域包:AgentCard 组装、JSON-RPC 桥接、SSE 客户端与 a2a_call_agent 工具。"""

import os

# A2A 观测统一由 server.telemetry 收口，禁用 a2a-sdk 已废弃的旧版自动埋点及其导入告警。
os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")

