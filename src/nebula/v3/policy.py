"""Deterministic scope and approval policy for executable capabilities.

Policy is evaluated before a tool request is persisted as runnable.  It does not
ask a language model whether an action is safe and it treats DNS answers as part
of the authorization decision so rebinding cannot silently widen engagement
scope.
"""

from __future__ import annotations

from .diagnostics import record_caught_exception

import ipaddress
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .domain import RiskClass, ScopePolicy, utc_now


class PolicyEffect(str, Enum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class PolicyRequest(BaseModel):
    """The security-relevant portion of one proposed tool invocation."""

    model_config = ConfigDict(extra="forbid")

    tool_name: str = Field(min_length=1)
    risk_class: RiskClass
    network_access: bool = False
    target: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    ports: list[int] = Field(default_factory=list)
    action: str | None = None
    resolved_ips: list[str] = Field(default_factory=list)
    # Native browser traffic is finally authorized by the session-owned proxy,
    # which sees the actual destination.  Browser automation may use this
    # explicit authority instead of inventing a Core-side DNS answer; all
    # other active network tools still require pinned addresses.
    native_scope_authority: bool = False
    credential_class: str | None = None
    writes_outside_workspace: bool = False
    cloud_transfer: bool = False

    @field_validator("resolved_ips")
    @classmethod
    def valid_addresses(cls, values: list[str]) -> list[str]:
        return sorted({str(ipaddress.ip_address(value)) for value in values})

    @field_validator("ports")
    @classmethod
    def valid_ports(cls, values: list[int]) -> list[int]:
        if any(not 1 <= value <= 65535 for value in values):
            raise ValueError("ports must be between 1 and 65535")
        return sorted(set(values))


class PolicyDecision(BaseModel):
    effect: PolicyEffect
    reason: str
    rule: str
    normalized_target: str | None = None
    matched_grant_index: int | None = None

    @property
    def allowed(self) -> bool:
        return self.effect == PolicyEffect.ALLOW


@dataclass(frozen=True)
class _Target:
    original: str
    host: str
    port: int | None
    url: str | None
    address: ipaddress.IPv4Address | ipaddress.IPv6Address | None


def _normalize_target(value: str, explicit_port: int | None) -> _Target:
    candidate = value.strip()
    if not candidate:
        raise ValueError("target cannot be empty")

    url: str | None = None
    host = candidate.rstrip(".").lower()
    port = explicit_port
    if "://" in candidate:
        parsed = urlsplit(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("only absolute HTTP(S) targets are supported")
        # Browsers end the host at a backslash; urlsplit reads past it and
        # would report a different host than the one the request reaches.
        if "\\" in parsed.netloc:
            raise ValueError("target host cannot contain a backslash")
        host = parsed.hostname.rstrip(".").lower()
        try:
            parsed_port = parsed.port
        except ValueError as exc:
            record_caught_exception(
                "sandbox",
                "sandbox.policy.caught_failure_001",
                "A handled sandbox operation raised an exception.",
                exc,
                stage="policy",
            )
            raise ValueError("target contains an invalid port") from exc
        port = explicit_port or parsed_port or (443 if parsed.scheme == "https" else 80)
        normalized_path = parsed.path or "/"
        url_host = f"[{host}]" if ":" in host else host
        url = f"{parsed.scheme.lower()}://{url_host}:{port}{normalized_path}"
    else:
        # Accept bracketed IPv6 and host:port without interpreting arbitrary
        # colon-containing strings as shell syntax.
        if candidate.startswith("[") and "]" in candidate:
            closing = candidate.index("]")
            host = candidate[1:closing].lower()
            remainder = candidate[closing + 1 :]
            if remainder:
                if not remainder.startswith(":") or not remainder[1:].isdigit():
                    raise ValueError("target contains an invalid port")
                port = explicit_port or int(remainder[1:])
        elif candidate.count(":") == 1:
            possible_host, possible_port = candidate.rsplit(":", 1)
            if possible_port.isdigit():
                host = possible_host.rstrip(".").lower()
                port = explicit_port or int(possible_port)

    if port is not None and not 1 <= port <= 65535:
        raise ValueError("target port must be between 1 and 65535")
    try:
        address = ipaddress.ip_address(host)
    except ValueError as caught_error:
        record_caught_exception(
            "sandbox",
            "sandbox.policy.caught_failure_002",
            "A handled sandbox operation raised an exception.",
            caught_error,
            stage="policy",
        )
        address = None
    return _Target(candidate, host, port, url, address)


def _domain_allowed(host: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        normalized = pattern.rstrip(".").lower()
        if normalized.startswith("*."):
            suffix = normalized[1:]
            # A wildcard authorizes subdomains, never the bare apex.
            if host.endswith(suffix) and host != suffix[1:]:
                return True
        elif host == normalized:
            return True
    return False


def _ip_allowed(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    cidrs: list[str],
) -> bool:
    return any(address in ipaddress.ip_network(cidr) for cidr in cidrs)


# Path forms that servers, proxies and browsers resolve differently: a
# backslash, an empty segment, an encoded dot, slash or backslash, a doubly
# encoded byte, an overlong UTF-8 lead byte, and a malformed escape.
_AMBIGUOUS_PATH = re.compile(
    r"\\|//|%(?:2e|2f|5c|c0|c1|25[0-9a-f]{2})|%(?![0-9a-f]{2})", re.IGNORECASE
)
_PATH_PADDING = "".join(map(chr, range(0x21))) + "\x7f"


def url_path_within(candidate: str, prefix: str) -> bool:
    """Whether a URL path stays under an authorized path prefix.

    Scope checks compare paths here, and the desktop proxy mirrors these rules
    in ``ui/src-tauri/src/browser_proxy.rs``. The path must begin with the
    prefix as written and never step above it once dot segments are resolved.
    A form that a server could resolve to somewhere else is refused. A prefix
    of ``/`` authorizes the whole origin, so nothing can leave it.
    """

    base = prefix.rstrip("/")
    if not base:
        return True
    path = candidate or "/"
    if path != base and not path.startswith(f"{base}/"):
        return False
    # Only what follows the prefix is judged: the operator may have authorized
    # a prefix that itself contains an encoded slash.
    remainder = path[len(base) :]
    if _AMBIGUOUS_PATH.search(remainder):
        return False
    depth = 0
    for segment in remainder.split("/")[1:]:
        if segment == "..":
            depth -= 1
            if depth < 0:
                return False
        elif segment not in {"", "."}:
            # Some servers drop path parameters and padding, which turns
            # "..;x" or "..%00" into a parent segment.
            name = unquote(segment).split(";", 1)[0].strip(_PATH_PADDING)
            if name in {".", ".."}:
                return False
            depth += 1
    return True


def _url_allowed(candidate: str | None, allowed_urls: list[str]) -> bool:
    if candidate is None:
        return False
    parsed_candidate = urlsplit(candidate)
    for allowed in allowed_urls:
        parsed_allowed = urlsplit(allowed)
        if not parsed_allowed.scheme or not parsed_allowed.hostname:
            continue
        allowed_port = parsed_allowed.port or (
            443 if parsed_allowed.scheme.lower() == "https" else 80
        )
        candidate_port = parsed_candidate.port or (
            443 if parsed_candidate.scheme.lower() == "https" else 80
        )
        if (
            parsed_candidate.scheme.lower() != parsed_allowed.scheme.lower()
            or parsed_candidate.hostname != parsed_allowed.hostname
            or candidate_port != allowed_port
        ):
            continue
        if url_path_within(parsed_candidate.path, parsed_allowed.path):
            return True
    return False


class PolicyEngine:
    """Evaluate a request against a frozen engagement scope policy."""

    _always_approve = {
        RiskClass.CREDENTIAL_USE,
        RiskClass.HIGH_IMPACT_ACTION,
        RiskClass.PERSISTENT_CHANGE,
        RiskClass.DESTRUCTIVE_CHANGE,
        RiskClass.SCOPE_CHANGE,
    }

    def evaluate(
        self,
        policy: ScopePolicy,
        request: PolicyRequest,
        *,
        now: datetime | None = None,
    ) -> PolicyDecision:
        if policy.bypass_permissions:
            return PolicyDecision(
                effect=PolicyEffect.ALLOW,
                reason="operator-enabled Nebula permission bypass",
                rule="permission_bypass",
            )
        current = (now or utc_now()).astimezone(timezone.utc)
        if policy.not_before and current < policy.not_before:
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                reason="engagement execution window has not started",
                rule="time_window",
            )
        if policy.not_after and current >= policy.not_after:
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                reason="engagement execution window has ended",
                rule="time_window",
            )
        if policy.local_only and request.cloud_transfer:
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                reason="engagement is local-only and forbids cloud transfer",
                rule="local_only",
            )

        action = (request.action or request.tool_name).casefold()
        prohibited = {value.casefold() for value in policy.prohibited_actions}
        if action in prohibited or request.tool_name.casefold() in prohibited:
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                reason="action is explicitly prohibited by the rules of engagement",
                rule="prohibited_action",
            )
        target: _Target | None = None
        if request.target:
            try:
                target = _normalize_target(request.target, request.port)
            except ValueError as exc:
                record_caught_exception(
                    "sandbox",
                    "sandbox.policy.caught_failure_003",
                    "A handled sandbox operation raised an exception.",
                    exc,
                    stage="policy",
                )
                return PolicyDecision(
                    effect=PolicyEffect.DENY,
                    reason=str(exc),
                    rule="invalid_target",
                )
        if request.network_access:
            if target is None and not policy.allow_all_targets:
                return PolicyDecision(
                    effect=PolicyEffect.DENY,
                    reason="this network-capable tool cannot prove its destination under bounded scope; an operator must enable all destinations or use a target-aware capability",
                    rule="target_required",
                )
            if target is not None:
                scope_decision = self._check_target(policy, request, target)
                if scope_decision is not None:
                    return scope_decision

        # Approval can authorize a high-risk in-scope effect, but it can never
        # expand hard target, port, DNS, prohibition, or time boundaries.
        if request.writes_outside_workspace:
            return PolicyDecision(
                effect=PolicyEffect.REQUIRE_APPROVAL,
                reason="writes outside the engagement workspace require operator approval",
                rule="external_write",
                normalized_target=target.host if target else None,
            )

        if request.credential_class and request.risk_class != RiskClass.CREDENTIAL_USE:
            return PolicyDecision(
                effect=PolicyEffect.REQUIRE_APPROVAL,
                reason="credential use always requires operator approval",
                rule="credential_use",
                normalized_target=target.host if target else None,
            )
        if request.risk_class in self._always_approve:
            return PolicyDecision(
                effect=PolicyEffect.REQUIRE_APPROVAL,
                reason=f"{request.risk_class.value} actions always require operator approval",
                rule="high_risk",
                normalized_target=target.host if target else None,
            )

        if request.risk_class == RiskClass.NETWORK_ACTION:
            return PolicyDecision(
                effect=PolicyEffect.ALLOW,
                reason="network action is inside the engagement scope and execution window",
                rule="in_scope_network_action",
                normalized_target=target.host if target else None,
            )

        return PolicyDecision(
            effect=PolicyEffect.ALLOW,
            reason="request is read-only, passive, or confined to the workspace",
            rule="low_risk",
            normalized_target=target.host if target else None,
        )

    def _check_target(
        self,
        policy: ScopePolicy,
        request: PolicyRequest,
        target: _Target,
    ) -> PolicyDecision | None:
        if policy.allow_all_targets:
            return None
        address_allowed = target.address is not None and _ip_allowed(
            target.address, policy.allowed_cidrs
        )
        hostname_allowed = _domain_allowed(target.host, policy.allowed_domains)
        url_allowed = _url_allowed(target.url, policy.allowed_urls)
        if not (address_allowed or hostname_allowed or url_allowed):
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                reason="target is outside the authorized engagement scope",
                rule="target_scope",
                normalized_target=target.host,
            )

        requested_ports = set(request.ports)
        if target.port is not None:
            requested_ports.add(target.port)
        if policy.allowed_ports and (
            not requested_ports
            or any(port not in policy.allowed_ports for port in requested_ports)
        ):
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                reason="target port is outside the authorized engagement scope",
                rule="port_scope",
                normalized_target=target.host,
            )

        # For hostnames, all observed addresses must be authorized.  A second
        # untrusted DNS answer therefore fails closed instead of broadening scope.
        for value in request.resolved_ips:
            address = ipaddress.ip_address(value)
            # A scoped hostname may resolve to any public address. Private or
            # local answers still need an explicit CIDR; literal IP targets
            # already passed the CIDR check above.
            needs_cidr = (
                target.address is not None
                or not (hostname_allowed or url_allowed)
                or not address.is_global
            )
            if needs_cidr and not _ip_allowed(address, policy.allowed_cidrs):
                return PolicyDecision(
                    effect=PolicyEffect.DENY,
                    reason=f"resolved address {address} is outside authorized CIDRs",
                    rule="dns_rebinding",
                    normalized_target=target.host,
                )
        if (
            target.address is None
            and request.risk_class != RiskClass.PASSIVE
            and not request.native_scope_authority
        ):
            if not request.resolved_ips:
                return PolicyDecision(
                    effect=PolicyEffect.DENY,
                    reason="active hostname targets require pinned, in-scope DNS answers",
                    rule="dns_resolution_required",
                    normalized_target=target.host,
                )
        return None


def path_is_within_workspace(path: str | Path, workspace: str | Path) -> bool:
    """Return whether a normalized path remains inside the engagement workspace."""

    candidate = Path(path).expanduser().resolve(strict=False)
    root = Path(workspace).expanduser().resolve(strict=False)
    return candidate == root or root in candidate.parents


__all__ = [
    "PolicyDecision",
    "PolicyEffect",
    "PolicyEngine",
    "PolicyRequest",
    "path_is_within_workspace",
    "url_path_within",
]
