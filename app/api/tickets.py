"""app/api/tickets.py — 工单查询接口（客服接手用）。

为什么单独一个路由文件，而不是塞进 qa.py：

qa.py 是「问答」域，调用方是终端用户；
工单查询是「人工介入」域，调用方是客服/管理员。
两者的鉴权和限流策略未来大概率不同，先按域拆开，
比以后从一个大文件里往外挪容易。

这个接口存在的唯一理由：
建单时工具层拿不到 session_id，因此工单里原本只有
标题、分类、优先级 —— 客服接手时看不到用户前面聊过什么。
`context_summary` 由 loop 在建单后异步回填，
必须有一个地方能把它读出来，否则写了等于没写。
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.api.deps import get_ticket_store
from app.services.ticket import TicketStore

router = APIRouter(prefix="/tickets", tags=["tickets"])


class TicketDetail(BaseModel):
    """工单完整信息。

    和 `create_ticket` 工具返回给模型的字段刻意不同：
    工具那边只返回 ticket_id / status / title / category / priority
    （模型只需要复述这几项），这里返回全部字段，因为看的是人。
    """

    ticket_id: str
    title: str
    category: str
    priority: str
    status: str
    summary: str = ""
    evidence: str = ""
    context_summary: str = ""
    # 刻意不返回 session_id。
    #
    # 原因：工单号是 T-YYYYMMDD-NNNN 的连续序号，而全站只有一个共享口令，
    # 「终端用户」和「客服」在鉴权上完全等价。一旦把 session_id 暴露出去，
    # 任何人遍历工单号就能拿到 session_id，再去 /qa/session/{id} 拉走
    # 别人的整段对话 —— 这等于把一个不可猜的能力凭证（12 位随机串）
    # 降级成从可枚举工单号查得到的字段。
    #
    # 客服真正需要的是 context_summary，不是原始会话句柄。
    created_at: str = ""
    updated_at: str = ""


@router.get("/{ticket_id}", response_model=TicketDetail, summary="查看工单详情（客服接手用）")
async def get_ticket(
    ticket_id: str,
    store: TicketStore = Depends(get_ticket_store),
) -> TicketDetail:
    """按工单号取完整记录。

    `context_summary` 可能是空串：建单后回填是异步的，
    如果摘要还没生成完、或者生成失败，这里就还是空的。
    前端应当把空串显示成「上下文生成中」，而不是报错 ——
    空上下文不影响工单本身可用。
    """
    # SQLite 是同步的，丢线程池避免阻塞事件循环（和 check_ticket_status 工具一致）
    record = await asyncio.to_thread(store.get, ticket_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"未找到工单 {ticket_id}")

    return TicketDetail(
        ticket_id=str(record.get("id", "")),
        title=str(record.get("title", "")),
        category=str(record.get("category", "")),
        priority=str(record.get("priority", "")),
        status=str(record.get("status", "")),
        summary=str(record.get("summary", "")),
        evidence=str(record.get("evidence", "")),
        context_summary=str(record.get("context_summary", "")),
        created_at=str(record.get("created_at", "")),
        updated_at=str(record.get("updated_at", "")),
    )
