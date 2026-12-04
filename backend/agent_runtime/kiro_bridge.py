"""Kiro Crew gateway adapter. Exposes spawn_run and terminate_session only.

Real Kiro Crew flow implemented here:

1. Exchange the app secret for a short-lived app token:
   ``POST {origin}/api/apps/{app}/token`` with header ``X-App-Secret``. The token is sent on
   every later call as the cookie ``mc_token_<gateway port>`` and is re-exchanged before
   ``expires_in`` elapses and once after a 401 or 403.
2. ``POST /api/spawn`` starts one run of one of the app's own agents. The body always carries
   ``include_memory``, ``include_lessons``, ``include_project`` and ``keep`` set to false
   (these are real spawn fields) and ``silent`` true.
3. ``GET /api/spawn/{id}?wait_secs=N`` is polled until ``done``. The ``result`` text must be one
   JSON object (a single ```json fence is tolerated).
4. ``DELETE /api/spawn/{id}`` removes the run. This is what ``terminate_session`` means: it
   cancels a running or queued run or deletes a finished one.

Isolation mapping: the four flags above are the real Kiro Crew equivalents of the isolation
switches. Because ``keep`` is never true, no conversation outlives its run, so
``POST /api/spawn/{id}/release`` is never needed and is not called. The continue endpoint is
forbidden: this client has no method for it and never requests that path.
"""

import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from backend.config import Settings
from backend.contracts.settings import GatewayModel


class SessionIsolationViolationError(Exception):
    pass


class KiroGatewayError(Exception):
    pass


class GatewayUnavailableError(KiroGatewayError):
    """The gateway could not answer (unreachable, signed out, still starting or erroring)."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class KiroSpawnRequest(BaseModel):
    """Every inheritance and retention switch is hard-locked to False."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    role: str
    packet_id: str
    system_prompt: str
    task_payload_json: str
    model: str | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)
    include_memory: Literal[False] = False
    include_lessons: Literal[False] = False
    include_project: Literal[False] = False
    keep: Literal[False] = False


class KiroRawRunResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    run_id: str
    session_id: str
    output: dict[str, Any]
    credits: Decimal | None = None


class KiroGatewayClientProtocol(Protocol):
    async def spawn_run(self, request: KiroSpawnRequest) -> KiroRawRunResponse: ...

    async def terminate_session(self, session_id: str) -> None: ...


_FLAGS = ("include_memory", "include_lessons", "include_project", "keep")
_FENCE = re.compile(r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n?```$", re.DOTALL)
_TOKEN_SAFETY_MARGIN_SECONDS = 30.0
_MAX_POLL_WAIT_SECONDS = 25.0
_POLL_HTTP_MARGIN_SECONDS = 10.0
_REAUTH_STATUSES = frozenset({401, 403})


def agent_name_for_role(app_name: str, role: str) -> str:
    """Return the agent name sent in ``POST /api/spawn``.

    Kiro Crew documents that an app starts only its own agents, written ``<app>--*``. Whether the
    ``agent`` field takes the bare name or the prefixed name is not confirmed by the docs, so the
    prefixed form is used here and is the single place to change it.
    """
    return f"{app_name}--{role}"


def verify_origin_proof(origin: str, secret: str, proof: str) -> bool:
    """True when proof is the hex HMAC-SHA256 of the origin keyed by the proxy secret."""
    expected = hmac.new(secret.encode("utf-8"), origin.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, proof.strip().lower())


def parse_result_json(text: str) -> dict[str, Any]:
    """Parse a run result as one JSON object, stripping a single ```json fence only."""
    body = text.strip()
    fenced = _FENCE.match(body)
    if fenced:
        body = fenced.group(1).strip()
    try:
        value = json.loads(body)
    except ValueError as exc:
        raise KiroGatewayError(f"run result is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise KiroGatewayError("run result must be one JSON object")
    return value


def parse_credits(value: object) -> Decimal | None:
    """The credits a finished run reports, as a non-negative Decimal, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        credits = Decimal(str(value))
    except InvalidOperation:
        return None
    return credits if credits.is_finite() and credits >= 0 else None


class TokenManager:
    """Holds the app token and re-exchanges the app secret before it expires."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        app_name: str,
        secret: str,
        clock: Callable[[], float] = time.monotonic,
        origin: str | None = None,
        origin_proof: str | None = None,
    ) -> None:
        self._http = http
        self._app_name = app_name
        self._secret = secret
        self._clock = clock
        self._origin = origin
        self._origin_proof = origin_proof
        self._token: str | None = None
        self._expires_at = 0.0

    def invalidate(self) -> None:
        self._token = None

    async def get(self) -> str:
        if self._token is None or self._clock() >= self._expires_at:
            await self._exchange()
        assert self._token is not None
        return self._token

    async def _exchange(self) -> None:
        if not self._app_name or not self._secret:
            raise KiroGatewayError("KIROCREW_APP_NAME and KIROCREW_PROXY_SECRET are required")
        # A gateway-spawned backend receives KIROCREW_GATEWAY_ORIGIN_PROOF and it is verified.
        # A self-managed backend (secret from POST /api/apps/register) has no proof, so the
        # check is skipped by design and the gateway URL comes from AGENTFORGE_KIRO_GATEWAY_URL.
        if self._origin_proof and self._origin is not None:
            if not verify_origin_proof(self._origin, self._secret, self._origin_proof):
                raise KiroGatewayError("gateway origin proof does not match; refusing the secret")
        try:
            response = await self._http.post(
                f"/api/apps/{self._app_name}/token", headers={"X-App-Secret": self._secret}
            )
            response.raise_for_status()
            data = response.json()
            token = str(data["token"])
            expires_in = float(data["expires_in"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise KiroGatewayError(f"token exchange failed: {exc.__class__.__name__}") from exc
        if not token:
            raise KiroGatewayError("token exchange returned an empty token")
        self._token = token
        self._expires_at = self._clock() + max(expires_in - _TOKEN_SAFETY_MARGIN_SECONDS, 0.0)


class HttpKiroGatewayClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        app_name: str = "",
        proxy_secret: str = "",
        origin_proof: str | None = None,
        model: str | None = None,
        max_turns: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._timeout = timeout_seconds
        self._app_name = app_name
        self._model = model
        self._max_turns = max_turns
        self._clock = clock
        parts = urlsplit(base_url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        self._cookie_name = f"mc_token_{port}"
        origin = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=origin, timeout=timeout_seconds, transport=transport
        )
        self._tokens = TokenManager(
            self._client,
            app_name,
            proxy_secret,
            clock=clock,
            origin=origin,
            origin_proof=origin_proof,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> "HttpKiroGatewayClient":
        secret = settings.kiro_proxy_secret
        return cls(
            settings.effective_gateway_url,
            settings.kiro_gateway_timeout_seconds,
            app_name=settings.kiro_app_name,
            proxy_secret=secret.get_secret_value() if secret else "",
            origin_proof=settings.kiro_gateway_origin_proof,
            model=settings.kiro_model,
            max_turns=settings.kiro_max_turns,
        )

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """Send one authenticated request, re-exchanging the token once after a 401 or 403."""
        response: httpx.Response | None = None
        for attempt in range(2):
            token = await self._tokens.get()
            response = await self._client.request(
                method,
                path,
                json=json_body,
                params=params,
                headers={"Cookie": f"{self._cookie_name}={token}"},
                timeout=timeout if timeout is not None else self._timeout,
            )
            if response.status_code in _REAUTH_STATUSES and attempt == 0:
                self._tokens.invalidate()
                continue
            break
        assert response is not None
        return response

    def _spawn_body(self, request: KiroSpawnRequest) -> dict[str, Any]:
        flags = request.model_dump()
        for flag in _FLAGS:
            if flags.get(flag) is not False:
                raise SessionIsolationViolationError(f"{flag} must be false on every spawn")
        body: dict[str, Any] = {
            "task": f"{request.system_prompt}\n\n{request.task_payload_json}",
            "agent": agent_name_for_role(self._app_name, request.role),
            "include_memory": False,
            "include_lessons": False,
            "include_project": False,
            "keep": False,
            "silent": True,
            "label": request.packet_id,
        }
        chosen_model = request.model or self._model
        if chosen_model:
            body["model"] = chosen_model
        if self._max_turns is not None:
            body["max_turns"] = self._max_turns
        return body

    async def spawn_run(self, request: KiroSpawnRequest) -> KiroRawRunResponse:
        body = self._spawn_body(request)
        try:
            response = await self._send("POST", "/api/spawn", json_body=body)
            response.raise_for_status()
            run_id = str(response.json()["id"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise KiroGatewayError(f"spawn_run failed: {exc.__class__.__name__}: {exc}") from exc
        try:
            output, credits = await self._await_output(
                run_id, request.timeout_seconds or self._timeout
            )
        except BaseException:
            await self._delete_quietly(run_id)
            raise
        return KiroRawRunResponse(run_id=run_id, session_id=run_id, output=output, credits=credits)

    async def _await_output(
        self, run_id: str, timeout: float
    ) -> tuple[dict[str, Any], Decimal | None]:
        deadline = self._clock() + timeout
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise KiroGatewayError(f"run {run_id} did not finish within {timeout}s")
            wait = min(remaining, _MAX_POLL_WAIT_SECONDS)
            try:
                response = await self._send(
                    "GET",
                    f"/api/spawn/{run_id}",
                    params={"wait_secs": int(wait) or 1},
                    timeout=wait + _POLL_HTTP_MARGIN_SECONDS,
                )
                response.raise_for_status()
                info = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise KiroGatewayError(f"polling run {run_id} failed: {exc}") from exc
            if not isinstance(info, dict):
                raise KiroGatewayError(f"polling run {run_id} returned a non-object body")
            if not info.get("done"):
                continue
            outcome = info.get("outcome")
            if outcome != "completed" or info.get("error"):
                detail = info.get("error") or "no detail"
                raise KiroGatewayError(f"run {run_id} ended with outcome {outcome!r}: {detail}")
            result = info.get("result")
            if not isinstance(result, str) or not result.strip():
                raise KiroGatewayError(f"run {run_id} completed with an empty result")
            return parse_result_json(result), parse_credits(info.get("credits"))

    async def _delete_quietly(self, run_id: str) -> None:
        try:
            await self._send("DELETE", f"/api/spawn/{run_id}")
        except (httpx.HTTPError, KiroGatewayError):
            return

    async def terminate_session(self, session_id: str) -> None:
        """Delete the run. DELETE cancels a live run or removes a finished one."""
        try:
            response = await self._send("DELETE", f"/api/spawn/{session_id}")
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise KiroGatewayError(f"terminate_session failed: {exc}") from exc

    async def _get_json(self, path: str) -> Any:
        try:
            response = await self._send("GET", path)
        except (httpx.HTTPError, KiroGatewayError) as exc:
            raise GatewayUnavailableError(f"gateway unreachable: {exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            code: str | None = None
            try:
                body = response.json()
                code = str(body["code"]) if isinstance(body, dict) and "code" in body else None
            except ValueError:
                code = None
            raise GatewayUnavailableError(
                f"gateway answered {response.status_code} for {path}", code=code
            )
        try:
            return response.json()
        except ValueError as exc:
            raise GatewayUnavailableError(f"gateway returned invalid JSON for {path}") from exc

    async def list_models(self) -> list[GatewayModel]:
        """The live ``GET /api/models`` list, as the dashboard pickers show it."""
        data = await self._get_json("/api/models")
        items = data.get("models") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise GatewayUnavailableError("gateway model list has an unexpected shape")
        models: list[GatewayModel] = []
        for item in items:
            if isinstance(item, str):
                models.append(GatewayModel(name=item))
            elif isinstance(item, dict):
                name = item.get("name") or item.get("id")
                if isinstance(name, str) and name:
                    description = item.get("description")
                    models.append(
                        GatewayModel(
                            name=name,
                            description=description if isinstance(description, str) else "",
                        )
                    )
        return models

    async def agent_catalog(self) -> JsonValue:
        """The live ``GET /api/agents/catalog`` answer, passed through as JSON."""
        data: JsonValue = await self._get_json("/api/agents/catalog")
        return data

    async def aclose(self) -> None:
        await self._client.aclose()
