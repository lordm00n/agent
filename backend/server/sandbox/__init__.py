"""Session 沙箱:生命周期(manager)与窄工作区接口(workspace)。"""

from .workspace import LocalWorkspaceBackend, SandboxWorkspace

__all__ = ["SandboxWorkspace", "LocalWorkspaceBackend"]
