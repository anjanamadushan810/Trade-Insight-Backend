from fastapi import APIRouter, Depends

from app.core.deps import require_admin_user
from app.models.domain import User

router = APIRouter(prefix="/admin", tags=["admin-status"])


@router.get("/status")
async def admin_status(admin: User = Depends(require_admin_user)) -> dict:
    """Verify DB-backed admin RBAC status."""
    return {"status": "ok", "admin_sub": str(admin.id)}
