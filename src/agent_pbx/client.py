from __future__ import annotations

from typing import Any

import httpx


def auth_headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


async def post_json(
    client: httpx.AsyncClient,
    path: str,
    payload: dict[str, Any],
    token: str | None = None,
) -> dict[str, Any]:
    response = await client.post(path, json=payload, headers=auth_headers(token))
    response.raise_for_status()
    return response.json()


async def get_json(
    client: httpx.AsyncClient, path: str, token: str | None = None
) -> Any:
    response = await client.get(path, headers=auth_headers(token))
    response.raise_for_status()
    return response.json()


class ScopeReviewError(ValueError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


async def request_scope_review(
    client: httpx.AsyncClient,
    token: str | None,
    review_key: str,
    suffix: str,
    payload: dict[str, str] | None,
) -> dict[str, Any]:
    headers = {**auth_headers(token), "X-Agent-PBX-Scope-Review": review_key}
    path = "/v1/scope-permissions" + suffix
    try:
        if payload is None:
            response = await client.get(path, headers=headers)
        else:
            response = await client.post(path, headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise ScopeReviewError(f"Scope review returned HTTP {status}.", status=status) from None
    except (httpx.HTTPError, ValueError):
        raise ScopeReviewError("Unable to read the scope review response.") from None
    if not isinstance(data, dict):
        raise ScopeReviewError("Invalid scope review response.")
    return data
