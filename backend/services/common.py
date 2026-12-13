"""service 层公共件 — 流程中断信号 + 裸错误体

service 层不能反向 import 路由层（会形成循环依赖），因此 `ai_error` 的等价实现
放在这里，供 bookkeeping / bookkeeping_amend 共用，避免每个 service 各写一份。
"""

from typing import Any


class FlowAbort(Exception):
    """流程提前结束：携带最终响应（dict 或 JSONResponse），不是错误路径。

    为什么用异常而不是一路 return：九步流程里每一步都可能提前收尾，逐层
    ``if err: return err`` 会把主流程撑成二十多行样板。抛异常后主流程只剩
    「按顺序调用」，收尾统一在一个 except 里。
    """

    def __init__(self, response: Any):
        super().__init__("flow aborted")
        self.response = response


def error_body(msg: str, *, code: str | None = None) -> dict:
    """与 routers/ai.py::ai_error 同构：HTTP 200 + 裸 {"error": "中文"}"""
    body: dict[str, Any] = {"error": msg}
    if code is not None:
        body["code"] = code
    return body
