"""知识库管理路由 — /api/admin/kb（M3，全部管理员专用，信封契约）

与 /api/admin/* 同一套 {code, message, data} 信封（utils.response.success_response），
**不要**套 AI 模块的裸 JSON 契约——管理端前端按信封解析。

权限：全部端点挂 get_current_admin（403 非管理员）——
知识库是全局公共知识源，录入/下线/重建都是成本与内容安全敏感操作。
"""
import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from services import kb as kb_service
from services.kb import KbDuplicated
from utils.auth import get_current_admin
from utils.response import success_response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/kb", tags=["admin-kb"])


def _strip_required(v: str) -> str:
    """必填文本：``min_length=1`` 挡不住 ``"   "``（整改 D7）"""
    v = v.strip()
    if not v:
        raise ValueError("不能为空或纯空白")
    return v


def _strip_optional(v: str | None) -> str | None:
    """可选文本：None 直通，给了就 strip 且不得为空白"""
    if v is None:
        return v
    v = v.strip()
    if not v:
        raise ValueError("不能为空白")
    return v


class KbEntryCreateIn(BaseModel):
    """新增知识条目入参（D7：必填性收敛到 schema，原先由 handler 手工判 → 400）"""
    title: str = Field(..., min_length=1, max_length=200, description="条目标题")
    category: str = Field(..., min_length=1, max_length=50, description="分类")
    tags: str | None = Field(None, max_length=255, description="逗号分隔标签")
    content: str = Field(..., min_length=1, max_length=200_000, description="markdown 正文")
    source_ref: str | None = Field(None, alias="sourceRef", max_length=500, description="引用依据")
    effective_date: date | None = Field(None, alias="effectiveDate", description="生效日期")
    expire_date: date | None = Field(None, alias="expireDate", description="失效日期")

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("title", "category", "content")
    @classmethod
    def _check_required_text(cls, v: str) -> str:
        return _strip_required(v)


class KbEntryUpdateIn(BaseModel):
    """更新知识条目入参（全可选=部分更新）"""
    title: str | None = Field(None, min_length=1, max_length=200, description="条目标题")
    category: str | None = Field(None, min_length=1, max_length=50, description="分类")
    tags: str | None = Field(None, max_length=255, description="逗号分隔标签")
    content: str | None = Field(None, min_length=1, max_length=200_000, description="markdown 正文")
    source_ref: str | None = Field(None, alias="sourceRef", max_length=500, description="引用依据")
    effective_date: date | None = Field(None, alias="effectiveDate", description="生效日期")
    expire_date: date | None = Field(None, alias="expireDate", description="失效日期")

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("title", "category", "content", "tags", "source_ref")
    @classmethod
    def _check_text(cls, v: str | None) -> str | None:
        return _strip_optional(v)


class KbSearchTestIn(BaseModel):
    """检索调试入参（运维验证「知识库里到底有没有这条」）"""
    query: str = Field(..., min_length=1, max_length=200, description="检索词")
    topK: int = Field(5, ge=1, le=20, description="返回条数（1~20）")

    @field_validator("query")
    @classmethod
    def _check_query(cls, v: str) -> str:
        return _strip_required(v)


def _entry_fields(body: KbEntryCreateIn | KbEntryUpdateIn) -> dict:
    """创建返回全字段；更新只返回显式传入的字段，保留 ``null`` 清空语义。"""
    fields = {
        "title": body.title,
        "category": body.category,
        "tags": body.tags,
        "content": body.content,
        "source_ref": body.source_ref,
        "effective_date": body.effective_date,
        "expire_date": body.expire_date,
    }
    if isinstance(body, KbEntryUpdateIn):
        return {name: value for name, value in fields.items() if name in body.model_fields_set}
    return fields


@router.post("/entries", summary="新增知识条目")
async def create_entry(
    body: KbEntryCreateIn,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """新增条目并触发向量化。409 = 内容重复（content_hash 撞唯一键）。"""
    try:
        data = await kb_service.create_entry(db, admin_id=admin_id, **_entry_fields(body))
    except KbDuplicated:
        raise HTTPException(409, "相同正文的知识条目已存在")
    return success_response(message="创建成功，正在后台索引", data=data)


@router.get("/entries", summary="知识条目列表")
async def list_entries(
    keyword: str = Query("", max_length=100),
    category: str = Query("", max_length=50),
    indexStatus: int | None = Query(None, ge=0, le=2),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    data = await kb_service.list_entries_view(
        db, keyword=keyword, category=category, index_status=indexStatus,
        page=page, size=size,
    )
    return success_response(message="获取成功", data=data)


@router.get("/entries/{entry_id}", summary="知识条目详情")
async def entry_detail(
    entry_id: int,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """条目详情 + chunk 列表 + 索引进度（排障用）"""
    return success_response(message="获取成功",
                            data=await kb_service.get_entry_detail(db, entry_id))


@router.put("/entries/{entry_id}", summary="更新知识条目")
async def update_entry(
    entry_id: int,
    body: KbEntryUpdateIn,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """部分更新。正文变化 → version+1 并重新向量化（元数据变化不重新 embed）。"""
    data = await kb_service.update_entry(db, entry_id, admin_id=admin_id,
                                         **_entry_fields(body))
    return success_response(message="更新成功", data=data)


@router.delete("/entries/{entry_id}", summary="下线知识条目")
async def delete_entry(
    entry_id: int,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """软下线：读路径立即不可见（回表校验），向量异步删除。"""
    return success_response(message="已下线",
                            data=await kb_service.delete_entry(
                                db, entry_id, admin_id=admin_id))


@router.post("/entries/{entry_id}/reindex", summary="重建条目向量索引")
async def reindex_entry(
    entry_id: int,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    return success_response(message="重建完成",
                            data=await kb_service.reindex_entry(db, entry_id))


@router.get("/stats", summary="知识库索引健康度")
async def kb_stats(
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """向量后端健康/计数、outbox 积压与失败数（运维面板与告警数据源）。"""
    return success_response(message="获取成功",
                            data=await kb_service.kb_stats(db))


@router.post("/search-test", summary="检索调试（不注入对话）")
async def search_test(
    body: KbSearchTestIn,
    admin_id: int = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """绕开对话闸门直接检索，返回命中条目 + 分数 + 来源（方案 §3.2）。

    ``gate=false`` 表示这句话在对话链路里根本不会触发检索（被规则闸门挡住），
    这正是「线上为什么不召回」的常见原因。检索故障按既有口径降级为
    ``mode=keyword/empty``，不返回 5xx。
    """
    return success_response(
        message="检索完成",
        data=await kb_service.search_test(db, body.query, body.topK),
    )
