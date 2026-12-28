from fastapi import APIRouter, Depends, Header, HTTPException, status

from app.core.security import decode_jwt_token

router = APIRouter(prefix="/admin", tags=["admin-reserved"])


def require_admin(authorization: str | None = Header(default=None)) -> dict:
    """Reserved RBAC guard for Phase 6 Trade-Insight-Admin endpoints."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required",
        )
    payload = decode_jwt_token(authorization.removeprefix("Bearer ").strip())
    if not payload or payload.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required",
        )
    return payload


@router.get("/status")
async def admin_stub_status(admin_claims: dict = Depends(require_admin)) -> dict:
    return {"status": "reserved_for_phase_6", "admin_sub": admin_claims.get("sub")}
