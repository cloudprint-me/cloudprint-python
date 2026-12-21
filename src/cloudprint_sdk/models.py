"""Public response models. Unknown fields are ignored for additive API updates."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, ClassVar, Generic, Literal, Self, TypeVar

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_validator

from ._schema import AgentStatus as AgentStatus
from ._schema import ColorMode as ColorMode
from ._schema import DuplexMode as DuplexMode
from ._schema import Intent as Intent
from ._schema import JobStatus as JobStatus
from ._schema import Orientation as Orientation
from ._schema import Permission as Permission
from ._schema import RawLanguage as RawLanguage
from ._schema import ScaleMode as ScaleMode

T = TypeVar("T")
UUID_PATTERN = r"^[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$"
_Identifier = Annotated[str, StringConstraints(pattern=UUID_PATTERN)]


class _Response(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, strict=True, hide_input_in_errors=True, allow_inf_nan=False
    )


class Page(_Response, Generic[T]):
    """One result page. Only an explicit null cursor ends the result set."""

    items: tuple[T, ...] = Field(alias="data")
    next_cursor: Annotated[str, StringConstraints(pattern=r"\S")] | None


class AccessToken(_Response):
    access_token: SecretStr = Field(repr=False, min_length=1)
    token_type: str
    expires_in: int = Field(gt=0)


class AccountToken(AccessToken):
    scope: str


class InstallationToken(AccessToken):
    installation_id: _Identifier
    account_id: _Identifier
    permissions: tuple[Permission, ...] = Field(min_length=1)


class AccountContext(_Response):
    account_id: _Identifier
    account_name: str
    client_app_id: _Identifier | None = None
    client_app_name: str | None = None
    application_id: _Identifier | None = None
    application_name: str | None = None
    authorization_mode: Literal["client_credentials", "app_installation"]
    installation_id: _Identifier | None
    scopes: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()

    @model_validator(mode="after")
    def check_authorization(self) -> Self:
        if self.authorization_mode == "app_installation":
            required = {"application_id", "application_name", "permissions"}
            if not self.installation_id:
                raise ValueError("An installation context requires an installation ID.")
        else:
            required = {"client_app_id", "client_app_name", "scopes"}
        if not required.issubset(self.model_fields_set):
            raise ValueError("Incomplete account authorization context.")
        return self


class AgentUpdate(_Response):
    status: Literal["up_to_date", "available", "required", "unknown"]
    current_version: str | None
    latest_version: str | None
    latest_update_version: str | None = None
    latest_commit: str | None = None
    minimum_supported_version: str | None
    channel: str
    required: bool


class Agent(_Response):
    id: str = Field(alias="agent_id")
    name: str
    status: AgentStatus
    agent_instance_id: str | None
    hostname: str | None
    version: str | None
    build_flavor: Literal["standard", "windows7-legacy"]
    update: AgentUpdate
    last_seen_at: datetime | None


class MediaSize(_Response):
    width_mm: float
    height_mm: float


class MediaProfile(MediaSize):
    dpi: int
    orientation: Orientation
    feed_type: str | None
    darkness: int | None
    speed: int | None


class LanguageProfile(_Response):
    language: RawLanguage
    version: str | None
    supported_commands: tuple[str, ...]
    max_bitmap_width_dots: int | None
    max_bitmap_height_dots: int | None
    compression_modes: tuple[str, ...]
    codepage: str | None


class PrinterCapabilities(_Response):
    backend: Literal["cups", "windows_native", "simulate"]
    language_profiles: tuple[LanguageProfile, ...]
    supports_custom_media: bool
    supports_orientation: bool
    supports_copies: bool
    supports_duplex: bool
    supports_color: bool
    supports_scaling: bool
    supports_offsets: bool
    supports_printable_area: bool
    supported_dpi: tuple[int, ...]
    supported_media_sizes: tuple[MediaSize, ...]
    supported_feed_types: tuple[str, ...]
    darkness_min: int | None
    darkness_max: int | None
    speed_min: int | None
    speed_max: int | None


class PrinterEndpoint(_Response):
    system_print_available: bool
    raw_passthrough_available: bool
    configuration_issue: str | None
    os: str | None
    driver_name: str | None
    port_name: str | None
    print_processor: str | None
    data_type: str | None
    connection_type: str | None
    default_media_profile_id: str | None
    default_media_profile: MediaProfile | None


class PrinterStatusEvidence(_Response):
    source: Literal["unknown", "configured", "cups_ipp", "windows_spooler"]
    reasons: tuple[str, ...]
    accepting_jobs: bool | None = None
    queued_jobs: int | None = None


class Printer(_Response):
    id: str = Field(alias="printer_id")
    agent_id: str
    local_identifier: str
    name: str
    status: Literal["online", "offline", "unknown"]
    last_seen_at: datetime | None
    agent_name: str | None
    agent_hostname: str | None
    agent_status: AgentStatus | None
    agent_last_seen_at: datetime | None
    capabilities: PrinterCapabilities
    endpoint: PrinterEndpoint
    status_evidence: PrinterStatusEvidence


class UploadedDocument(_Response):
    id: str = Field(alias="document_id")
    original_filename: str
    mime_type: str
    document_format: Literal["pdf", "raw"]
    document_raw_language: RawLanguage | None
    size_bytes: int


class PrintJob(_Response):
    id: str = Field(alias="print_job_id")
    document_id: str
    document_mime_type: str
    document_format: Literal["pdf", "raw"]
    document_raw_language: RawLanguage | None
    printer_id: str
    status: JobStatus
    copies: int
    intent: Intent
    color_mode: ColorMode
    duplex_mode: DuplexMode
    media_width_mm: float | None
    media_height_mm: float | None
    dpi: int | None
    scale_mode: ScaleMode
    orientation: Orientation
    offset_x_mm: float
    offset_y_mm: float
    margin_top_mm: float
    margin_right_mm: float
    margin_bottom_mm: float
    margin_left_mm: float
    created_at: datetime
    reserved_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    failure_reason: str | None

    @property
    def is_terminal(self) -> bool:
        return self.status in ("printed", "failed", "cancelled")


class AgentPage(Page[Agent]):
    items: tuple[Agent, ...] = Field(alias="agents")


class PrinterPage(Page[Printer]):
    items: tuple[Printer, ...] = Field(alias="printers")


class PrintJobPage(Page[PrintJob]):
    items: tuple[PrintJob, ...] = Field(alias="print_jobs")


class AccountHealth(_Response):
    agent_count: int
    online_agent_count: int
    printer_count: int
    online_printer_count: int
    last_seen_at: datetime | None


class ManagedAccount(_Response):
    relationship_id: str
    developer_account_id: str
    cloudprint_account_id: str
    external_customer_id: str
    name: str
    application_id: str
    installation_id: str | None
    agent_enrollment_id: str | None
    agent_onboarding_expires_at: datetime | None
    agent_onboarding_url: SecretStr | None = Field(repr=False)
    onboarding_status: Literal["provisioning", "waiting_for_agent", "ready", "failed"]
    status: Literal["provisioning", "active", "suspended", "closed"]
    created_at: datetime
    updated_at: datetime


class ManagedAccountView(ManagedAccount):
    health: AccountHealth

    @property
    def is_ready_to_print(self) -> bool:
        return (
            self.status == "active"
            and self.installation_id is not None
            and self.health.online_agent_count > 0
            and self.health.online_printer_count > 0
        )


class IssuedInvitation(_Response):
    id: str = Field(alias="agent_enrollment_id")
    expires_at: datetime
    agent_onboarding_url: SecretStr = Field(repr=False)
    status: Literal["pending"]


class Invitation(_Response):
    id: str = Field(alias="agent_enrollment_id")
    name: str
    status: Literal["pending", "claimed", "expired", "revoked"]
    expires_at: datetime
    created_at: datetime
    agent_id: str | None
    claimed_at: datetime | None
    revoked_at: datetime | None


class ManagedAgent(_Response):
    id: str = Field(alias="agent_id")
    name: str
    status: AgentStatus
    agent_instance_id: str | None
    hostname: str | None
    version: str | None
    last_seen_at: datetime | None
    created_at: datetime | None
    revoked_at: datetime | None


class Usage(_Response):
    period: str
    starts_at: datetime
    ends_at: datetime
    managed_accounts: int
    active_agents: int
    print_jobs: int


class Installer(_Response):
    filename: str
    platform: Literal["macos", "windows", "windows7", "linux"]
    architecture: str
    format: str
    size_bytes: int
    sha256: str
    supports_browser_launch: bool = False
    compatibility_alias: bool = False
    download_url: str


class Release(_Response):
    version: str
    channel: str
    published_at: datetime | None
    installers: tuple[Installer, ...]


class ReleaseCatalog(_Response):
    available: bool
    channel: str | None
    releases: tuple[Release, ...]
    unavailable_reason: str | None = None
