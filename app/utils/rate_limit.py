from fastapi import Request
from fastapi.responses import JSONResponse
import time
from typing import Callable
from app.database import redis_client
from app.config import get_settings

settings = get_settings()


class DistributedRateLimiter:
    def __init__(self, requests: int = None, window: int = None):
        self.requests = requests or settings.RATE_LIMIT_REQUESTS
        self.window = window or settings.RATE_LIMIT_WINDOW
    
    async def __call__(self, request: Request, call_next: Callable):
        client_ip = request.client.host
        if "x-forwarded-for" in request.headers:
            client_ip = request.headers["x-forwarded-for"].split(",")[0].strip()
        
        key = f"rate_limit:{client_ip}"
        
        try:
            current_time = int(time.time())
            pipeline = redis_client.pipeline()
            pipeline.zremrangebyscore(key, 0, current_time - self.window)
            pipeline.zcard(key)
            pipeline.zadd(key, {str(current_time): current_time})
            pipeline.expire(key, self.window)
            
            results = await pipeline.execute()
            request_count = results[1]
            
            if request_count >= self.requests:
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": "Rate limit exceeded. Please try again later.",
                        "requests_per_window": self.requests,
                        "window_seconds": self.window
                    }
                )
        except Exception as e:
            print(f"Rate limiter error: {e}")
        
        response = await call_next(request)
        return response
