"""将站内 Agent 与绑定的已发布 Skills 组装为标准 a2a-sdk AgentCard。"""

from a2a.compat.v0_3 import types as v03

from server.db.models import Agent


def build_agent_card(agent: Agent, bindings: list[tuple], *, base_url: str) -> v03.AgentCard:
    endpoint = f"{base_url.rstrip('/')}/a2a/agents/{agent.id}"
    skills = [
        v03.AgentSkill(
            id=skill.id,
            name=skill.name,
            description=skill.description or skill.name,
            tags=[skill.name],
        )
        for _b, skill, _version in bindings
    ]
    return v03.AgentCard(
        name=agent.name,
        description=f"站内 Agent：{agent.name}",
        url=endpoint,
        version="1.0.0",
        capabilities=v03.AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=skills,
        security_schemes={
            "bearer": v03.SecurityScheme(
                root=v03.HTTPAuthSecurityScheme(scheme="bearer", bearer_format="JWT")
            )
        },
        security=[{"bearer": []}],
    )
