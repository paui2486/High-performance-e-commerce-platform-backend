"""
在主機上重設密碼，產生一次性的臨時密碼。管理員的密碼只能用這個指令重設（API 不接受）。

    docker-compose exec app1 python -m app.jobs.reset_password <username>
"""
import argparse
import asyncio
import sys

from fastapi import HTTPException

from app.database import SessionLocal, engine, redis_cache_client, redis_client
from app.repositories.user import user_repo
from app.services.admin_users import reset_password


async def main(username: str) -> int:
    try:
        async with SessionLocal() as db:
            user = await user_repo.get_by_username(db, username=username)
            if user is None:
                print(f"User not found: {username}", file=sys.stderr)
                return 1
            user_id = user.id
            await db.rollback()
            result = await reset_password(db, None, user_id, reason="reset_password command")
        print(f"{username} (id {user_id}): temporary password {result.temporary_password} "
              f"(expires {result.expires_at.isoformat(timespec='seconds')})")
        if not result.user.is_active:
            print("Note: this account is deactivated", file=sys.stderr)
        return 0
    except HTTPException as exc:
        print(f"Failed: {exc.detail}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
        await redis_client.aclose(close_connection_pool=True)
        await redis_cache_client.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("username")
    sys.exit(asyncio.run(main(parser.parse_args().username)))
