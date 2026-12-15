"""Desktop settings and manual sync for the Zepp connection."""

from secrets import token_urlsafe
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.engine import get_db_session
from src.db.models import ZeppConnection
from src.db.owner import get_owner_id
from src.sync.zepp import ZeppSyncError, sync_zepp, terra_client, terra_json, zepp_provider

router = APIRouter()


class WidgetSession(BaseModel):
    url: str


def require_desktop_request(x_coros_desktop: str = Header(default="")) -> None:
    # A cross-origin form cannot add this header, and browsers preflight requests that do.
    if x_coros_desktop != "1":
        raise HTTPException(status_code=403, detail="Use desktop Settings to manage Zepp.")


@router.get("/status")
async def zepp_status(db: AsyncSession = Depends(get_db_session)) -> dict[str, bool | str | None]:
    connection = await db.get(ZeppConnection, get_owner_id())
    provider = zepp_provider()
    return {
        "provider": provider or "direct",
        "configured": provider is not None,
        "connected": bool(
            provider
            and connection
            and (connection.terra_user_id if provider == "terra" else connection.last_sync_at)
        ),
        "pending": bool(provider == "terra" and connection and not connection.terra_user_id),
        "last_sync_at": connection.last_sync_at.isoformat()
        if connection and connection.last_sync_at
        else None,
    }


@router.post("/connect", dependencies=[Depends(require_desktop_request)])
async def connect_zepp(db: AsyncSession = Depends(get_db_session)) -> dict[str, str]:
    if zepp_provider() != "terra":
        raise HTTPException(status_code=503, detail="Terra sign-in is unavailable in this setup.")
    owner_id = get_owner_id()
    await db.execute(
        insert(ZeppConnection)
        .values(user_id=owner_id, reference_id=token_urlsafe(32))
        .on_conflict_do_nothing(index_elements=[ZeppConnection.user_id])
    )
    connection = await db.get(ZeppConnection, owner_id, with_for_update=True)
    if connection is None or connection.terra_user_id:
        raise HTTPException(status_code=409, detail="A Zepp account is already connected.")
    try:
        async with terra_client() as client:
            response = await terra_json(
                client,
                "auth/generateWidgetSession",
                payload={
                    "providers": "ZEPP",
                    "reference_id": connection.reference_id,
                    "auth_success_redirect_url": get_settings().zepp_return_url,
                    "auth_failure_redirect_url": get_settings().zepp_return_url,
                },
            )
        url = WidgetSession.model_validate(response).url
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc not in {
            "access.tryterra.co",
            "widget.tryterra.co",
        }:
            raise ZeppSyncError("Terra returned an invalid sign-in address.")
    except ZeppSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=502, detail="Terra returned an invalid sign-in response."
        ) from exc
    await db.commit()
    return {"url": url}


@router.post("/sync", dependencies=[Depends(require_desktop_request)])
async def sync_zepp_now(db: AsyncSession = Depends(get_db_session)) -> dict[str, int]:
    if zepp_provider() is None:
        raise HTTPException(status_code=503, detail="Set your Zepp App Token on the server.")
    try:
        count = await sync_zepp(db, manual=True)
    except ZeppSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(
            status_code=502, detail="The connection returned invalid Zepp data."
        ) from exc
    if count is None:
        raise HTTPException(status_code=409, detail="Finish signing in to Zepp before syncing.")
    await db.commit()
    return {"days": count}
