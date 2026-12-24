"""
在主機上指定使用者角色，用於建立第一個管理員（註冊 API 不能指定 admin）。

    docker-compose exec app1 python -m app.jobs.set_user_role <username> admin
"""
import argparse
import asyncio
import sys

from fastapi import HTTPException

from app.database import SessionLocal, engine, redis_cache_client, redis_client
from app.models.user import UserRole
from app.repositories.user import user_repo
from app.services.admin_users import change_user


async def main(username: str, role: UserRole) -> int:
    try:
        async with SessionLocal() as db:
            user = await user_repo.get_by_username(db, username=username)
            if user is None:
                print(f"User not found: {username}", file=sys.stderr)
                return 1
            if not user.is_active:
                print(f"User is deactivated: {username}", file=sys.stderr)
                return 1
            user_id = user.id
            await db.rollback()
            result = await change_user(db, None, user_id, role=role, reason="set_user_role command")
        print(f"{username} (id {user_id}): role={result.user.role.value}{'' if result.changed else ' (unchanged)'}")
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
    parser.add_argument("role", choices=[r.value for r in UserRole])
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.username, UserRole(args.role))))
