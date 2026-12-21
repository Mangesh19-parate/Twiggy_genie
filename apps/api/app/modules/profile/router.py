import uuid

from fastapi import APIRouter, Depends

from app.modules.auth.deps import get_profile_service, require_session_user
from app.modules.profile.schemas import ProfileResponse, ProfileUpdateRequest
from app.modules.profile.service import ProfileService

router = APIRouter(prefix="/api/profile", tags=["profile"])


@router.get("", response_model=ProfileResponse)
async def get_profile(
    user_id: uuid.UUID = Depends(require_session_user),
    profiles: ProfileService = Depends(get_profile_service),
) -> ProfileResponse:
    return ProfileResponse(**(await profiles.get_profile(user_id)))


@router.put("", response_model=ProfileResponse)
async def update_profile(
    body: ProfileUpdateRequest,
    user_id: uuid.UUID = Depends(require_session_user),
    profiles: ProfileService = Depends(get_profile_service),
) -> ProfileResponse:
    return ProfileResponse(**(await profiles.update_profile(user_id, body)))
