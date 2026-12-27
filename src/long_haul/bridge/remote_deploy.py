"""Deploy requested over the tailnet, from the owner's phone.

This lets a tailnet caller make the Fleet host use its SSH access, so it is off unless the host was
started with ``--allow-remote-deploy`` and the caller is an operator signed in as the owner (tagged
devices and other users never qualify). A web page open on the owner's device carries the same
tailnet identity, so browser requests are refused: every call needs a custom header, which a
cross-origin page cannot send without a preflight the bridge never answers, and no ``Origin``.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from http import HTTPStatus
from typing import Any

from .deploy_control import DeployControl
from .identity import Caller, Role

HEADER = "X-Long-Haul-Deploy"


class RemoteDeploy:
    def __init__(self, control: DeployControl, owners: Iterable[str]) -> None:
        self.control = control
        self.owners = frozenset(owner.casefold() for owner in owners)

    def refusal(self, caller: Caller, headers: Mapping[str, str]) -> str | None:
        login = caller.peer.login
        if not caller.has(Role.OPERATOR) or caller.peer.tagged or login is None or login.casefold() not in self.owners:
            return "only the Fleet owner may deploy"
        if headers.get(HEADER) != "1" or headers.get("Origin") is not None:
            return "deploy requests must come from the Long Haul app"
        return None

    def get(self, route: str, query: Mapping[str, list[str]]) -> tuple[HTTPStatus, Mapping[str, Any]]:
        if route == "/v1/deploy/plan":
            found = self.control.plan(query.get("peer", [""])[0])
            return (HTTPStatus.OK, found) if found else (HTTPStatus.NOT_FOUND, {"error": "unknown device"})
        if route == "/v1/deploy/run":
            found = self.control.job(query.get("id", [""])[0])
            return (HTTPStatus.OK, found) if found else (HTTPStatus.NOT_FOUND, {"error": "unknown run"})
        return HTTPStatus.NOT_FOUND, {"error": "not found"}

    def post(self, caller: Caller, body: object) -> tuple[HTTPStatus, Mapping[str, Any]]:
        status, reply = self.control.run(body, by=caller.peer.node_name)
        # 200 rather than 202: the reply has a body the app reads
        return (HTTPStatus.OK if status == HTTPStatus.ACCEPTED else status), reply
