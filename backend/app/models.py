from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ---------------- Sync ----------------
class P2pInfo(BaseModel):
    hosts: List[str] = Field(default_factory=list, max_length=8)
    port: int = 0
    platform: str = ""
    app_version: str = ""


class SyncPushRequest(BaseModel):
    device_id: str = ""
    client_timestamp: int = 0  # v1 cursor (epoch ms); ignored when since_rev is present
    since_rev: Optional[int] = None  # v2 cursor
    reminders: List[Dict[str, Any]] = Field(default_factory=list)
    memories: List[Dict[str, Any]] = Field(default_factory=list)
    projects: List[Dict[str, Any]] = Field(default_factory=list)
    tasks: List[Dict[str, Any]] = Field(default_factory=list)
    events: List[Dict[str, Any]] = Field(default_factory=list)
    plan_blocks: List[Dict[str, Any]] = Field(default_factory=list)
    clipboard_items: List[Dict[str, Any]] = Field(default_factory=list)
    birthdays: List[Dict[str, Any]] = Field(default_factory=list)
    holidays: List[Dict[str, Any]] = Field(default_factory=list)
    schedules: List[Dict[str, Any]] = Field(default_factory=list)
    goals: List[Dict[str, Any]] = Field(default_factory=list)
    calendar_notes: List[Dict[str, Any]] = Field(default_factory=list)
    p2p: Optional[P2pInfo] = None


# ---------------- Auth / Device ----------------
class DeviceRegisterRequest(BaseModel):
    admin_token: Optional[str] = None
    # Alternative to the admin token: a single-use code from POST /api/auth/pairing-codes.
    pairing_code: Optional[str] = Field(None, max_length=20)
    device_id: str = Field(min_length=1, max_length=100)
    device_name: str = Field(min_length=1, max_length=200)
    platform: str = Field("", max_length=40)


class DeviceRegisterResponse(BaseModel):
    device_id: str
    device_name: str
    api_token: str
    message: str


class DeviceItem(BaseModel):
    device_id: str
    device_name: str
    created_at: int
    last_seen_at: int
    is_revoked: int
    platform: str = ""
    app_version: str = ""
    p2p_hosts: List[str] = Field(default_factory=list)
    p2p_port: int = 0
    last_sync_at: int = 0
    app_id: str = ""


class PairingCodeResponse(BaseModel):
    code: str
    expires_at: int


class TokenRotateResponse(BaseModel):
    device_id: str
    api_token: str
    previous_valid_until: int


class WhoAmIResponse(BaseModel):
    device_id: str
    device_name: str = ""
    platform: str = ""


class CapabilitiesResponse(BaseModel):
    """What this server can actually do, so clients never show features that do not exist."""
    api_contract: int
    sync_protocol: int
    schema_version: int
    server_version: str
    features: Dict[str, bool]


class DeviceRevokeRequest(BaseModel):
    admin_token: Optional[str] = None
    device_id: str


# ---------------- Health ----------------
class HealthResponse(BaseModel):
    """Public callers get status/version only. Resource and data statistics are returned
    only with a valid device token (Authorization) or the admin token (X-Admin-Token)."""
    status: str
    version: str
    schema_version: int
    detail: bool = False
    uptime_seconds: Optional[float] = None
    cpu_percent: Optional[float] = None
    ram_used_mb: Optional[float] = None
    ram_total_mb: Optional[float] = None
    db_size_bytes: Optional[int] = None
    registered_devices: Optional[int] = None
    total_memories: Optional[int] = None
    active_reminders: Optional[int] = None
    open_tasks: Optional[int] = None
    server_rev: Optional[int] = None
    last_backup_at: Optional[int] = None
