"""Pydantic request models for API validation (system boundary)."""

from __future__ import annotations

from ipaddress import ip_address, ip_network
import re
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from mirenai.domain.blocklist import normalize_override_domain
from mirenai.domain.policy import VALID_ACTIONS, WILDCARD
from mirenai.domain.notifications import normalize_query_type_flags
from mirenai.integrations.discord import validate_webhook_url

_VALID_PROTOCOLS = {"udp", "tcp"}
_VALID_DEFAULT_ACTIONS = {"deny", "forward"}
_VALID_MODES = {"forward", "deny"}


def _check_client(value: str) -> str:
    if value != WILDCARD:
        ip_address(value)  # raises ValueError for bad addresses
    return value


def _check_port(value: int) -> int:
    if not 1 <= value <= 65535:
        raise ValueError("port must be between 1 and 65535")
    return value


def _check_tls_server_name(value: str | None) -> str | None:
    if value is None:
        return None
    name = value.strip().rstrip(".").encode("idna").decode("ascii").lower()
    if not name or len(name) > 253 or any(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is None
        for label in name.split(".")
    ):
        raise ValueError("tls_server_name must be a DNS hostname")
    try:
        ip_address(name)
    except ValueError:
        return name
    raise ValueError("tls_server_name must be a DNS hostname, not an IP address")


def _check_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("url must be an http(s) URL")
    return value


def _check_interval_hours(value: int) -> int:
    if value < 1:
        raise ValueError("update_interval_hours must be at least 1")
    return value


def _check_interval_seconds(value: int) -> int:
    if value < 1:
        raise ValueError("update_interval_seconds must be at least 1")
    return value


def _check_cidr(value: str) -> str:
    try:
        # strict=False canonicalizes host bits (10.2.10.5/24 -> 10.2.10.0/24).
        return str(ip_network(value, strict=False))
    except ValueError as exc:
        raise ValueError("cidr must be a valid IPv4/IPv6 network, e.g. 10.2.10.0/24") from exc


class PolicyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client: str
    domain: str
    action: str
    override_response: str | None = None
    override_ttl: int = Field(default=300, ge=0, le=2147483647)
    enabled: bool = True
    description: str | None = None

    @field_validator("client")
    @classmethod
    def _validate_client(cls, value: str) -> str:
        return _check_client(value)

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("domain must not be empty")
        return value

    @field_validator("action")
    @classmethod
    def _validate_action(cls, value: str) -> str:
        if value not in VALID_ACTIONS:
            raise ValueError(f"action must be one of {sorted(VALID_ACTIONS)}")
        return value

    @model_validator(mode="after")
    def _override_requires_response(self) -> PolicyCreate:
        if self.action == "override":
            if not (self.override_response or "").strip():
                raise ValueError("override_response is required when action is 'override'")
            for value in (self.override_response or "").split(","):
                try:
                    ip_address(value.strip())
                except ValueError as exc:
                    raise ValueError("override_response must contain comma-separated IP addresses") from exc
        return self


class PolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client: str | None = None
    domain: str | None = None
    action: str | None = None
    override_response: str | None = None
    override_ttl: int | None = None
    enabled: bool | None = None
    description: str | None = None

    @field_validator("client")
    @classmethod
    def _validate_client(cls, value: str | None) -> str | None:
        return _check_client(value) if value is not None else value

    @field_validator("action")
    @classmethod
    def _validate_action(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_ACTIONS:
            raise ValueError(f"action must be one of {sorted(VALID_ACTIONS)}")
        return value


class ClientModeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: str

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, value: str) -> str:
        if value not in _VALID_MODES:
            raise ValueError(f"mode must be one of {sorted(_VALID_MODES)}")
        return value


class UpstreamCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    address: str
    port: int = 53
    protocol: str = "udp"
    use_tls: bool = False
    tls_server_name: str | None = None
    enabled: bool = True
    priority: int = 100

    @field_validator("tls_server_name")
    @classmethod
    def _validate_tls_server_name(cls, value: str | None) -> str | None:
        return _check_tls_server_name(value)

    @model_validator(mode="after")
    def _validate_tls(self) -> UpstreamCreate:
        if self.use_tls:
            if not self.tls_server_name:
                raise ValueError("tls_server_name is required when use_tls is true")
            if "port" not in self.model_fields_set:
                self.port = 853
        return self

    @field_validator("address")
    @classmethod
    def _validate_address(cls, value: str) -> str:
        ip_address(value)
        return value

    @field_validator("port")
    @classmethod
    def _validate_port(cls, value: int) -> int:
        return _check_port(value)

    @field_validator("protocol")
    @classmethod
    def _validate_protocol(cls, value: str) -> str:
        if value not in _VALID_PROTOCOLS:
            raise ValueError(f"protocol must be one of {sorted(_VALID_PROTOCOLS)}")
        return value


class UpstreamUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    address: str | None = None
    port: int | None = None
    protocol: str | None = None
    use_tls: bool = False
    tls_server_name: str | None = None
    enabled: bool | None = None
    priority: int | None = None

    @field_validator("tls_server_name")
    @classmethod
    def _validate_tls_server_name(cls, value: str | None) -> str | None:
        return _check_tls_server_name(value)

    @field_validator("address")
    @classmethod
    def _validate_address(cls, value: str | None) -> str | None:
        if value is not None:
            ip_address(value)
        return value

    @field_validator("port")
    @classmethod
    def _validate_port(cls, value: int | None) -> int | None:
        return _check_port(value) if value is not None else value

    @field_validator("protocol")
    @classmethod
    def _validate_protocol(cls, value: str | None) -> str | None:
        if value is not None and value not in _VALID_PROTOCOLS:
            raise ValueError(f"protocol must be one of {sorted(_VALID_PROTOCOLS)}")
        return value


class HostUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_name: str | None = None
    icon: str | None = None
    excluded_from_blocklist: bool | None = None
    flag_new_domains: bool | None = None
    new_domain_monitoring: bool | None = None

    @model_validator(mode="after")
    def _validate_monitoring_alias(self) -> HostUpdate:
        if (
            self.flag_new_domains is not None and self.new_domain_monitoring is not None
            and self.flag_new_domains != self.new_domain_monitoring
        ):
            raise ValueError("flag_new_domains and new_domain_monitoring must agree")
        return self

    @field_validator("device_name")
    @classmethod
    def _validate_device_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            return None
        if len(trimmed) > 255:
            raise ValueError("device_name must be at most 255 characters")
        return trimmed

    @field_validator("icon")
    @classmethod
    def _validate_icon(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            return None
        if len(trimmed) > 255:
            raise ValueError("icon must be at most 255 characters")
        return trimmed


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cache_enabled: bool | None = None
    cache_max_ttl: int | None = None
    cache_min_ttl: int | None = None
    cache_max_entries: int | None = None
    negative_cache_ttl: int = Field(default=3600, ge=0, le=2147483647)
    forward_timeout: float | None = None
    default_action: str | None = None
    refresh_seconds: int | None = None
    query_flush_seconds: int | None = None
    log_queries: bool | None = None
    ipv6_enabled: bool | None = None
    drop_private_ptr: bool | None = None
    discord_notifications_enabled: bool = False
    discord_webhook_url: str = ""
    discord_query_types: dict[str, StrictBool] = Field(default_factory=dict)

    @field_validator("discord_query_types")
    @classmethod
    def _validate_discord_query_types(cls, value: dict[str, bool]) -> dict[str, bool]:
        return normalize_query_type_flags(value)

    @field_validator("discord_webhook_url")
    @classmethod
    def _validate_discord_webhook(cls, value: str) -> str:
        return validate_webhook_url(value)

    @field_validator("default_action")
    @classmethod
    def _validate_default_action(cls, value: str | None) -> str | None:
        if value is not None and value not in _VALID_DEFAULT_ACTIONS:
            raise ValueError(f"default_action must be one of {sorted(_VALID_DEFAULT_ACTIONS)}")
        return value


class BlocklistCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str
    update_interval_hours: int = 24
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name must not be empty")
        return value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        return _check_url(value)

    @field_validator("update_interval_hours")
    @classmethod
    def _validate_interval(cls, value: int) -> int:
        return _check_interval_hours(value)


class BlocklistUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    url: str | None = None
    update_interval_hours: int | None = None
    enabled: bool | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("name must not be empty")
        return value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str | None) -> str | None:
        return _check_url(value) if value is not None else value

    @field_validator("update_interval_hours")
    @classmethod
    def _validate_interval(cls, value: int | None) -> int | None:
        return _check_interval_hours(value) if value is not None else value


class BlocklistOverrideCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: str

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, value: str) -> str:
        normalized = normalize_override_domain(value)
        if normalized is None:
            raise ValueError("domain must be a valid domain name")
        return normalized


class LocalZoneCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url: str
    update_interval_seconds: int = 86400
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name must not be empty")
        return value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        return _check_url(value)

    @field_validator("update_interval_seconds")
    @classmethod
    def _validate_interval(cls, value: int) -> int:
        return _check_interval_seconds(value)


class LocalZoneUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    url: str | None = None
    update_interval_seconds: int | None = None
    enabled: bool | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("name must not be empty")
        return value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str | None) -> str | None:
        return _check_url(value) if value is not None else value

    @field_validator("update_interval_seconds")
    @classmethod
    def _validate_interval(cls, value: int | None) -> int | None:
        return _check_interval_seconds(value) if value is not None else value


class TrustedNetworkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cidr: str
    description: str | None = None

    @field_validator("cidr")
    @classmethod
    def _validate_cidr(cls, value: str) -> str:
        return _check_cidr(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None
