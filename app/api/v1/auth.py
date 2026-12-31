from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.deriv_oauth import build_user_profile, issue_auth_session
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.rate_limiter import enforce_ip_rate_limit
from app.core.security import decode_jwt_token, extract_token_subject_id
from app.models.domain import User
from app.schemas.auth import AuthSessionOut, RefreshTokenIn, UserProfileOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/me", response_model=UserProfileOut)
async def get_me(user: User = Depends(get_current_user)) -> UserProfileOut:
    return build_user_profile(user)


@router.post("/refresh", response_model=AuthSessionOut)
async def refresh_session(
    body: RefreshTokenIn,
    _: None = Depends(enforce_ip_rate_limit("auth_refresh", 25, 60)),
    db: AsyncSession = Depends(get_db),
) -> AuthSessionOut:
    payload = decode_jwt_token(body.refresh_token)
    user_id = extract_token_subject_id(payload) if payload and payload.get("type") == "refresh" else None
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        )
    user = (
        await db.execute(select(User).options(selectinload(User.accounts)).where(User.id == user_id))
    ).scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )
    return issue_auth_session(user)


@router.post("/logout")
async def logout(_: User = Depends(get_current_user)) -> dict:
    return {"status": "logged_out"}
