# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = ["tau2 @ git+https://github.com/sierra-research/tau2-bench.git@v1.0.1", "audioop-lts"]
# ///
"""仅在 Python 3.13 运行。stdout 专用于协议，官方框架掌管 trial、工具和评分。"""

import json
import sys
from contextlib import redirect_stdout
from itertools import count


def main(pipe):
    from tau2.agent.base_agent import HalfDuplexAgent
    from tau2.agent.llm_agent import AGENT_INSTRUCTION, SYSTEM_PROMPT
    from tau2.data_model.message import AssistantMessage, MultiToolMessage, ToolMessage
    from tau2.data_model.simulation import TextRunConfig
    from tau2.metrics.agent_metrics import compute_metrics
    from tau2.registry import registry
    from tau2.runner import get_tasks
    from tau2.runner.batch import run_tasks

    if "--help" in sys.argv:
        print("τ³ v1.0.1 worker: use pytest evals/ -m tau3", file=pipe)
        return
    request = json.loads(sys.stdin.readline())
    sequence = count(1)

    def send(kind, **data):
        print(json.dumps({"type": kind, **data}), file=pipe, flush=True)

    class ProxyAgent(HalfDuplexAgent):
        def get_init_state(self, message_history=None):
            trial = next(sequence)
            send("ready", trial=trial, tools=[t.openai_schema["function"] for t in self.tools],
                 policy=SYSTEM_PROMPT.format(domain_policy=self.domain_policy, agent_instruction=AGENT_INSTRUCTION),
                 history=[m.model_dump(mode="json") for m in message_history or []])
            return trial

        def generate_next_message(self, message, state):
            if isinstance(message, (ToolMessage, MultiToolMessage)):
                results = message.tool_messages if isinstance(message, MultiToolMessage) else [message]
                send("results", trial=state, results=[m.model_dump(mode="json") for m in results])
            else:
                send("user", trial=state, content=message.content)
            reply = json.loads(sys.stdin.readline())
            if reply["trial"] != state:
                raise ValueError("trial mismatch")
            return AssistantMessage(role="assistant", content=reply.get("content"),
                                    tool_calls=reply.get("calls")), state

    registry.register_agent_factory(lambda tools, domain_policy, **kw: ProxyAgent(tools, domain_policy), "eval_proxy")
    config = TextRunConfig(domain=request["domain"], agent="eval_proxy", llm_agent=request["model"],
                           llm_user=request["user_model"], num_trials=request["trials"], seed=42,
                           max_concurrency=1, max_retries=0)
    tasks = get_tasks(config.domain, task_ids=[request["task_id"]])
    if len(tasks) != 1 or tasks[0].id != request["task_id"]:
        raise ValueError("task not found")
    results = run_tasks(config, tasks, console_display=False)
    runs = sorted(results.simulations, key=lambda s: s.trial)
    for run in runs:
        if run.reward_info is None or run.termination_reason.value.endswith("_error"):
            send("error", error=(run.info or {}).get("error_type", run.termination_reason.value))
            return
    metrics = compute_metrics(results)
    send("finished", rewards=[s.reward_info.reward for s in runs], pass_hat=metrics.pass_hat_ks)


if __name__ == "__main__":
    try:
        with redirect_stdout(sys.stderr):
            main(sys.__stdout__)
    except Exception as exc:
        if "--help" in sys.argv:
            raise
        print(json.dumps({"type": "error", "error": type(exc).__name__}), flush=True)
        sys.exit(1)
