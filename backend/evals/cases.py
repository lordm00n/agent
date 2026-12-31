"""本地评测数据与只允许上传的索引字段。"""

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).parent
SELECTIONS = yaml.safe_load((ROOT / "benchmarks/selections.yaml").read_text())
DATASETS = {"regression": "agent-regression", "gaia": "gaia-2023-validation", "tau3": "tau3-bench-v1.0.1"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Case:
    source: str
    id: str
    group: str = ""
    data: dict = field(default_factory=dict, repr=False)

    @property
    def index(self):
        fields = {"benchmark": self.source, "case_id": self.id}
        if self.source == "regression":
            return {**fields, "case_revision": digest(self.data)}
        spec = SELECTIONS[self.source]
        fields.update(source_version=spec["revision"], split=spec["split"])
        fields["level" if self.source == "gaia" else "domain"] = self.group
        return {**fields, "case_revision": digest(fields)}


def trials(source, profile):
    return 4 if source == "tau3" and profile == "full" else 1


def select(source, groups, profile):
    plan = SELECTIONS[source]["groups"]
    if groups.keys() != plan.keys() or profile not in ("smoke", "regression", "full"):
        raise ValueError(f"{source}: invalid groups or profile")
    selected = []
    for group, spec in plan.items():
        ids = sorted(groups[group])
        positions = spec["regression"]
        if not (len(set(ids)) == len(ids) == spec["total"]
                and 0 < spec["smoke"] < len(positions) == len(set(positions))
                and 1 <= min(positions) <= max(positions) <= len(ids)):
            raise ValueError(f"{source}/{group}: check dataset version and selections.yaml")
        if profile != "full":
            if profile == "smoke":
                positions = positions[:spec["smoke"]]
            ids = [ids[i - 1] for i in positions]
        selected.extend((group, id_) for id_ in ids)
    return selected


ToolName = Literal["read", "write", "edit", "bash", "web_search", "web_extract",
                   "view_image", "skill", "codemode", "sub_agent", "a2a_call_agent"]


class Expectations(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    required_tools: list[ToolName] = []
    forbidden_tools: list[ToolName] = []
    output_contains: list[str] = []
    workspace_unchanged: bool = False


class BusinessCase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9_.-]+$")
    files: dict[str, str] = {}
    messages: list[str] = Field(min_length=1)
    expect: Expectations

    @model_validator(mode="after")
    def validate_inputs(self):
        e = self.expect
        if not any(e.model_dump().values()) or set(e.required_tools) & set(e.forbidden_tools):
            raise ValueError("empty or conflicting expectations")
        if not all(s.strip() for s in self.messages + e.output_contains):
            raise ValueError("empty input or output check")
        for name in self.files:
            path = PurePosixPath(name)
            if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in name or "\0" in name:
                raise ValueError("unsafe workspace path")
        return self


def business_cases(directory=ROOT / "cases"):
    cases = {}
    for file in sorted(directory.glob("*.yaml")):
        for row in yaml.safe_load(file.read_text()):
            case = BusinessCase.model_validate(row)
            if case.id in cases:
                raise ValueError(f"duplicate case: {case.id}")
            cases[case.id] = Case("regression", case.id, data=case.model_dump())
    if not cases:
        raise ValueError("empty regression dataset")
    return list(cases.values())
