"""模型列表只读路由:从后端 config.toml 暴露安全元信息,绝不泄露 api_key 或 base_url。"""

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from server.api.deps import get_current_user

router = APIRouter(prefix="/api/v1", dependencies=[Depends(get_current_user)])


class ModelItemOut(BaseModel):
    id: str
    provider: str
    context_window: int | None = None
    is_default: bool = False
    input_modalities: list[str] = ["text"]


class ModelsResponseOut(BaseModel):
    default_model: str
    vision_model: str | None = None
    models: list[ModelItemOut]


@router.get("/models", response_model=ModelsResponseOut)
async def list_models(request: Request) -> ModelsResponseOut:
    settings = request.app.state.settings
    default_id = settings.default_model or settings.model
    if settings.models:
        items = [
            ModelItemOut(
                id=m.id,
                provider=m.provider,
                context_window=m.compaction_profile.context_window if m.compaction_profile else None,
                is_default=m.id == default_id,
                input_modalities=list(m.input_modalities),
            )
            for m in settings.models.values()
            if m.supports_tools
        ]
    else:
        items = [
            ModelItemOut(
                id=default_id,
                provider="default",
                context_window=settings.compaction_profile.context_window if settings.compaction_profile else None,
                is_default=True,
                input_modalities=list(settings.input_modalities),
            )
        ]
    return ModelsResponseOut(
        default_model=default_id,
        vision_model=settings.vision_model or None,
        models=items,
    )
