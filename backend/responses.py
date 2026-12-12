"""统一 API 响应格式 - 所有路由返回一致的结构"""

from typing import Any


def ok(
    data: Any = None,
    message: str = "",
    message_key: str | None = None,
    message_params: dict | None = None,
) -> dict:
    """成功响应"""
    result: dict[str, Any] = {"success": True}
    if data is not None:
        result["data"] = data
    if message:
        result["message"] = message
    if message_key:
        result["message_key"] = message_key
        if message_params:
            result["message_params"] = message_params
    return result


def items(items: list, total: int, page: int = 1, page_size: int = 20) -> dict:
    """分页列表响应"""
    total_pages = max(1, (total + page_size - 1) // page_size)
    return {
        "success": True,
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def error(message: str, code: int = 400) -> dict:
    """统一错误响应"""
    return {"success": False, "error": message, "code": code}
