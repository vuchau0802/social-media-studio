from fastapi import APIRouter, Query

from app.repositories.accounts import list_accounts

router = APIRouter(prefix="/accounts", tags=["accounts"])


@router.get("")
def get_accounts(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    return list_accounts(limit=limit, offset=offset)