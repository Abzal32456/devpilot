import jwt
from pydantic import BaseModel

from app.core.config import Settings


class InvalidToken(Exception):
    """Raised when the bearer token is missing claims, expired, or fails verification."""


class TokenClaims(BaseModel):
    github_id: int
    login: str
    name: str | None = None
    email: str | None = None
    avatar_url: str | None = None


def decode_access_token(token: str, settings: Settings) -> TokenClaims:
    """Verify a short-lived token minted by the Next.js server and return its claims."""
    try:
        payload = jwt.decode(
            token,
            settings.auth_jwt_secret,
            algorithms=["HS256"],
            audience=settings.auth_jwt_audience,
            issuer=settings.auth_jwt_issuer,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
        )
        return TokenClaims(
            github_id=int(payload["sub"]),
            login=payload["login"],
            name=payload.get("name"),
            email=payload.get("email"),
            avatar_url=payload.get("picture"),
        )
    except (jwt.PyJWTError, KeyError, ValueError, TypeError) as exc:
        raise InvalidToken(str(exc)) from exc
