"""Tailscale-backed caller identity and role policy for the Bridge.

Tailscale is the authenticated transport plane (architecture invariant 9). The
Bridge never issues its own credentials or accounts: for every request it asks
the local ``tailscaled`` which node and user own the peer address, then maps
that identity onto three roles. Tailnet ACLs decide who can reach the Bridge at
all; optional Tailscale *app capability* grants refine roles centrally.
"""
from __future__ import annotations

import ipaddress
import json
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from ..mcp.identity import AuthenticatedPrincipal

BRIDGE_CAPABILITY = "github.com/ph34r-ph/long-haul/cap/bridge"
_TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_TAGGED_LOGIN = "tagged-devices"


class Role(StrEnum):
    OBSERVER = "observer"
    OPERATOR = "operator"
    WORKER = "worker"


ALL_ROLES: frozenset[Role] = frozenset(Role)


class PermissionDenied(Exception):
    """The authenticated caller lacks the role required by an operation."""


@dataclass(frozen=True)
class TailnetPeer:
    """The node/user pair that ``tailscale whois`` attributes to an address."""

    node_id: str
    node_name: str
    host_name: str | None
    login: str | None
    display_name: str | None
    tags: tuple[str, ...] = ()
    os: str | None = None
    capability_grants: tuple[Mapping[str, Any], ...] = ()
    has_capability: bool = False

    @property
    def tagged(self) -> bool:
        return bool(self.tags)

    def public_view(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node": self.node_name,
            "host": self.host_name,
            "login": self.login,
            "display_name": self.display_name,
            "tags": list(self.tags),
            "os": self.os,
        }


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _grant_values(cap_map: object, capability: str) -> tuple[bool, tuple[Mapping[str, Any], ...]]:
    if not isinstance(cap_map, Mapping) or capability not in cap_map:
        return False, ()
    raw = cap_map[capability]
    values = raw if isinstance(raw, list) else [raw]
    grants: list[Mapping[str, Any]] = []
    for value in values:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                continue
        if isinstance(value, Mapping):
            grants.append(value)
    return True, tuple(grants)


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _node_identity(node: Mapping[str, Any]) -> tuple[str, str]:
    node_id = _text(node.get("StableID")) or (str(node["ID"]) if node.get("ID") is not None else None)
    node_name = _text(node.get("Name")) or _text(node.get("ComputedName"))
    if node_id is None or node_name is None:
        raise ValueError("whois node lacks a stable identity")
    return node_id, node_name


def parse_whois(payload: Mapping[str, Any], capability: str = BRIDGE_CAPABILITY) -> TailnetPeer:
    """Normalize a ``tailscale whois --json`` response; raise ValueError when unusable."""
    node = payload.get("Node")
    if not isinstance(node, Mapping):
        raise ValueError("whois response has no node")  # noqa: TRY004 - callers treat any malformed whois as ValueError
    node_id, node_name = _node_identity(node)
    hostinfo = _mapping(node.get("Hostinfo"))
    tags = tuple(tag for tag in node.get("Tags") or () if isinstance(tag, str))
    user = _mapping(payload.get("UserProfile"))
    login = None if tags else _text(user.get("LoginName"))
    if login == _TAGGED_LOGIN:
        login = None
    has_capability, grants = _grant_values(payload.get("CapMap"), capability)
    return TailnetPeer(
        node_id=node_id,
        node_name=node_name.rstrip("."),
        host_name=_text(hostinfo.get("Hostname")) or _text(node.get("ComputedName")),
        login=login,
        display_name=None if login is None else _text(user.get("DisplayName")),
        tags=tags,
        os=_text(hostinfo.get("OS")),
        capability_grants=grants,
        has_capability=has_capability,
    )


def _grant_roles(grant: Mapping[str, Any]) -> Iterable[Role]:
    roles = grant.get("roles")
    if not isinstance(roles, list):
        return ()
    known = {role.value: role for role in Role}
    return (known[name] for name in roles if isinstance(name, str) and name in known)


@dataclass(frozen=True)
class RolePolicy:
    """Map a tailnet identity onto Bridge roles without a second account system.

    An app-capability grant for the Bridge, when present, is authoritative.
    Otherwise the owner logins receive every role, tagged infrastructure nodes
    may observe and contribute compute, and other users are denied.
    """

    owner_logins: frozenset[str]
    tagged_roles: frozenset[Role] = frozenset({Role.OBSERVER, Role.WORKER})

    def __post_init__(self) -> None:
        object.__setattr__(self, "owner_logins", frozenset(login.casefold() for login in self.owner_logins))

    def roles_for(self, peer: TailnetPeer) -> frozenset[Role]:
        if peer.has_capability:
            return frozenset(role for grant in peer.capability_grants for role in _grant_roles(grant))
        if peer.tagged:
            return self.tagged_roles
        if peer.login is not None and peer.login.casefold() in self.owner_logins:
            return ALL_ROLES
        return frozenset()


@dataclass(frozen=True)
class Caller:
    peer: TailnetPeer
    roles: frozenset[Role]
    address: str

    @property
    def principal(self) -> AuthenticatedPrincipal:
        claims = {"node": self.peer.node_name, "address": self.address}
        if self.peer.tags:
            claims["tags"] = ",".join(self.peer.tags)
        return AuthenticatedPrincipal(
            issuer="tailscale",
            subject=self.peer.node_id,
            name=self.peer.login or self.peer.node_name,
            claims=claims,
        )

    def has(self, role: Role) -> bool:
        return role in self.roles

    def require(self, role: Role) -> None:
        if role not in self.roles:
            raise PermissionDenied(role.value)

    def public_view(self) -> dict[str, Any]:
        return {**self.peer.public_view(), "roles": sorted(role.value for role in self.roles)}


class WhoisSource(Protocol):
    def whois(self, address: str) -> Mapping[str, Any] | None: ...


class TailscaleCli:
    """Query the local tailscaled through its CLI, which is portable across OSes."""

    def __init__(self, binary: str = "tailscale", timeout_s: float = 5.0) -> None:
        self.binary = binary
        self.timeout_s = timeout_s

    def _json(self, *args: str) -> dict[str, Any] | None:
        try:
            completed = subprocess.run(
                [self.binary, *args], capture_output=True, timeout=self.timeout_s, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0:
            return None
        try:
            value = json.loads(completed.stdout)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def whois(self, address: str) -> dict[str, Any] | None:
        return self._json("whois", "--json", address)

    def status(self) -> dict[str, Any] | None:
        return self._json("status", "--json")


def self_login(status: Mapping[str, Any] | None) -> str | None:
    """Return the login that owns the local node, used as the default owner."""
    if not status:
        return None
    me = status.get("Self")
    users = status.get("User")
    if not isinstance(me, Mapping) or not isinstance(users, Mapping):
        return None
    profile = users.get(str(me.get("UserID")))
    login = profile.get("LoginName") if isinstance(profile, Mapping) else None
    return login if isinstance(login, str) and login != _TAGGED_LOGIN else None


def tailnet_address(value: str) -> str | None:
    """Return the canonical address when it lies in Tailscale's ranges."""
    try:
        address = ipaddress.ip_address(value.strip().strip("[]"))
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address in _TAILNET_V4 or address in _TAILNET_V6:
        return str(address)
    return None


def _is_loopback(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


class TailnetAuthenticator:
    """Resolve request peers to tailnet callers, failing closed on any doubt.

    In direct mode the Bridge listens on a tailnet address and the TCP peer is
    the caller. Behind ``tailscale serve`` the Bridge listens on loopback and
    the proxy appends the real tailnet address to ``X-Forwarded-For``; only the
    final hop is trusted because earlier hops are caller-controlled.
    """

    cache_ttl_s = 30.0
    max_cache = 512

    def __init__(
        self,
        source: WhoisSource,
        policy: RolePolicy,
        *,
        trust_forwarded: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.source = source
        self.policy = policy
        self.trust_forwarded = trust_forwarded
        self.clock = clock
        self._cache: OrderedDict[str, tuple[float, Mapping[str, Any] | None]] = OrderedDict()
        self._lock = threading.Lock()

    def effective_address(self, peer_address: str, forwarded_for: str | None) -> str | None:
        if _is_loopback(peer_address):
            if not self.trust_forwarded or not forwarded_for:
                return None
            return tailnet_address(forwarded_for.split(",")[-1])
        return tailnet_address(peer_address)

    def _lookup(self, address: str) -> Mapping[str, Any] | None:
        now = self.clock()
        with self._lock:
            cached = self._cache.get(address)
            if cached is not None and now - cached[0] < self.cache_ttl_s:
                self._cache.move_to_end(address)
                return cached[1]
        payload = self.source.whois(address)
        with self._lock:
            self._cache[address] = (now, payload)
            self._cache.move_to_end(address)
            while len(self._cache) > self.max_cache:
                self._cache.popitem(last=False)
        return payload

    def authenticate(self, peer_address: str, forwarded_for: str | None = None) -> Caller | None:
        address = self.effective_address(peer_address, forwarded_for)
        if address is None:
            return None
        payload = self._lookup(address)
        if payload is None:
            return None
        try:
            peer = parse_whois(payload)
        except ValueError:
            return None
        return Caller(peer=peer, roles=self.policy.roles_for(peer), address=address)


class StaticAuthenticator:
    """Development-only identity for a loopback Bridge with no tailnet.

    It accepts loopback peers only and gives them a fixed identity; it exists so
    an emulator or test can exercise the API without impersonating a tailnet.
    """

    def __init__(self, login: str, roles: frozenset[Role] = ALL_ROLES) -> None:
        self.peer = TailnetPeer(
            node_id="dev-loopback", node_name="localhost", host_name="localhost",
            login=login, display_name=login,
        )
        self.roles = roles

    def authenticate(self, peer_address: str, forwarded_for: str | None = None) -> Caller | None:
        if not _is_loopback(peer_address):
            return None
        return Caller(peer=self.peer, roles=self.roles, address=peer_address)
