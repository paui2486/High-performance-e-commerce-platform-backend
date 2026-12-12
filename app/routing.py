from typing import Callable

from fastapi import Request, Response
from fastapi.routing import APIRoute

from app.database import WRITE_SESSION_STATE_KEY
from app.services.product_cache import invalidate_marked


class CommitBeforeResponseRoute(APIRoute):
    """
    在回應送出「之前」commit 這個 request 的寫入 session。

    FastAPI 0.104 的 yield dependency 是在回應送出之後才收尾，若在 get_db 裡 commit，
    client 收到 200 時資料可能還沒寫入（註冊後立即登入偶發 401），commit 失敗時更會變成假成功。

    規則：
    - endpoint 拋出例外：不 commit，交給 get_db 收尾 rollback。
    - 回應狀態碼 >= 400：不 commit，交給 get_db 收尾 rollback。
    - commit 失敗：例外往上拋，client 收到 500，而不是已送出的 200。
    - commit 成功後刪除這個交易改動過的商品快取（app/services/product_cache.py）：
      必須在 commit 之後，否則併發讀取會在 commit 前以舊資料回填快取。

    所有 /api 路由都必須使用這個 route class（tests/test_routing.py 會檢查），
    否則寫入不會被 commit。
    """

    def get_route_handler(self) -> Callable:
        original_handler = super().get_route_handler()

        async def handler(request: Request) -> Response:
            response = await original_handler(request)
            session = getattr(request.state, WRITE_SESSION_STATE_KEY, None)
            if session is not None and session.in_transaction() and response.status_code < 400:
                await session.commit()
                await invalidate_marked(session)
            return response

        return handler
