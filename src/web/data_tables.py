"""业务数据表目录及安全预览。"""

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse

from src import data_tables
from src.web.result_cleaning import owner_id, work
from src.web.user_manager import get_current_user_required

router = APIRouter(prefix="/api/data-tables", tags=["data-tables"])


@router.get("")
async def tables(module: str = "", category: str = "", q: str = "", start: date | None = None, end: date | None = None,
                 page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100), user=Depends(get_current_user_required)):
    return await work(data_tables.list_tables, owner_id(user), module, category, q, start, end, page, limit)


@router.get("/{table_id}")
async def detail(table_id: UUID, user=Depends(get_current_user_required)):
    owner = owner_id(user)
    row = await work(data_tables.get_record, owner, str(table_id))
    return await work(data_tables.describe, owner, row, inspect_rows=True)


@router.get("/{table_id}/preview")
async def preview(table_id: UUID, page: int = Query(1, ge=1), user=Depends(get_current_user_required)):
    return await work(data_tables.preview, owner_id(user), str(table_id), page)


@router.get("/{table_id}/download")
async def download(table_id: UUID, user=Depends(get_current_user_required)):
    path, filename = await work(data_tables.download, owner_id(user), str(table_id))
    return FileResponse(path, filename=filename, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
