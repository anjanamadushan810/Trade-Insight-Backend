from typing import List, Optional
from pydantic import BaseModel


class BotCatalogOut(BaseModel):
    slug: str
    name: str
    tagline: str
    category: str
    contract_type: str
    badge: Optional[str] = None
    risk_level: str
    route: str
    icon_key: str

    model_config = {"from_attributes": True}


class AnnouncementOut(BaseModel):
    id: int
    title: str
    summary: str
    tag: str
    target_route: str

    model_config = {"from_attributes": True}


class PlatformBootstrapOut(BaseModel):
    platform_name: str
    maintenance_mode: bool
    default_stake: float
    max_stake: float
    default_take_profit: float
    default_stop_loss: float
    deriv_public_ws_url: str
    tools: List[BotCatalogOut]
    announcements: List[AnnouncementOut]
