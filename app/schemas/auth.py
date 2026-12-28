from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, Field


class DerivOAuthClientOut(BaseModel):
    configured: bool
    environment: str
    app_id: str
    client_id: str
    authorize_url: str
    redirect_uri: str
    scopes: str


class DerivAppOut(BaseModel):
    app_key: str
    name: str
    app_id: str
    client_id: str
    redirect_uri: str
    scopes: str
    is_default: bool

    model_config = {"from_attributes": True}


class DerivOAuthExchangeIn(BaseModel):
    code: str = Field(..., min_length=1)
    code_verifier: str = Field(..., min_length=32, max_length=128)
    state: str = Field(..., min_length=8)
    redirect_uri: Optional[str] = None


class DerivOAuthLinkIn(BaseModel):
    login_id: str = Field(..., min_length=2, max_length=64)


class DerivAccountOut(BaseModel):
    login_id: str
    account_type: str
    currency: str
    is_active: bool
    needs_reconnect: bool
    token_expires_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class UserProfileOut(BaseModel):
    id: int
    deriv_user_id: str
    email: Optional[str] = None
    display_name: Optional[str] = None
    role: str
    active_account: Optional[DerivAccountOut] = None
    accounts: List[DerivAccountOut] = []
    needs_reconnect: bool = False


class AuthSessionOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserProfileOut


class RefreshTokenIn(BaseModel):
    refresh_token: str = Field(..., min_length=10)
