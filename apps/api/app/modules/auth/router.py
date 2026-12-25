import ipaddress
import uuid

from fastapi import APIRouter, Depends, Request, Response

from app.core.config import get_settings
from app.core.security import SESSION_COOKIE_NAME, TOKEN_TTL
from app.modules.auth.deps import get_auth_service, require_session_user
from app.modules.auth.schemas import (
    AuthUserResponse,
    EvalTokenRequest,
    EvalTokenResponse,
    LoginRequest,
    SignupRequest,
    TokenCreateResponse,
)
from app.modules.auth.service import AuthService

router = APIRouter(prefix="/api", tags=["auth"])


def _set_session_cookie(response: Response, raw_token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=int(TOKEN_TTL["session"].total_seconds()),
        httponly=True,
        secure=get_settings().cookie_secure,
        samesite="lax",
        path="/",
    )


def _is_trusted_proxy(
    host: str, networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in networks)


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for")
    if not peer:
        return "unknown"
    networks = get_settings().trusted_proxy_networks()
    if forwarded and _is_trusted_proxy(peer, networks):
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        for hop in reversed(hops):
            try:
                ip = ipaddress.ip_address(hop)
            except ValueError:
                continue
            if not any(ip in net for net in networks):
                return str(ip)
        for hop in hops:
            try:
                return str(ipaddress.ip_address(hop))
            except ValueError:
                continue
    return peer


@router.post("/auth/signup", response_model=AuthUserResponse, status_code=201)
async def signup(
    body: SignupRequest,
    response: Response,
    auth: AuthService = Depends(get_auth_service),
) -> AuthUserResponse:
    user_id, email, raw_token = await auth.signup(body)
    _set_session_cookie(response, raw_token)
    return AuthUserResponse(user_id=user_id, email=email)


@router.post("/auth/login", response_model=AuthUserResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    auth: AuthService = Depends(get_auth_service),
) -> AuthUserResponse:
    user_id, email, raw_token = await auth.login(body.email, body.password, _client_ip(request))
    _set_session_cookie(response, raw_token)
    return AuthUserResponse(user_id=user_id, email=email)


@router.post("/auth/logout")
async def logout(
    request: Request,
    response: Response,
    auth: AuthService = Depends(get_auth_service),
) -> dict[str, bool]:
    await auth.logout(request.cookies.get(SESSION_COOKIE_NAME))
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=get_settings().cookie_secure,
        samesite="lax",
    )
    return {"ok": True}


@router.post("/tokens", response_model=TokenCreateResponse, status_code=201)
async def create_mcp_token(
    user_id: uuid.UUID = Depends(require_session_user),
    auth: AuthService = Depends(get_auth_service),
) -> TokenCreateResponse:
    raw_token, expires_at = await auth.create_mcp_token(user_id)
    return TokenCreateResponse(token=raw_token, expires_at=expires_at)


@router.delete("/tokens")
async def revoke_mcp_tokens(
    user_id: uuid.UUID = Depends(require_session_user),
    auth: AuthService = Depends(get_auth_service),
) -> dict[str, int]:
    revoked = await auth.revoke_mcp_tokens(user_id)
    return {"revoked": revoked}


@router.post("/eval/token", response_model=EvalTokenResponse)
async def create_eval_token(
    body: EvalTokenRequest,
    request: Request,
    auth: AuthService = Depends(get_auth_service),
) -> EvalTokenResponse:
    token = await auth.create_eval_token(body, _client_ip(request))
    return EvalTokenResponse(token=token)
