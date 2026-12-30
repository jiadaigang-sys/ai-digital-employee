"""第 04 步 · 会话线程注册表与 Redis 分布式排他锁（对应文档 05e & 07a04）。"""

import logging
import uuid
from contextlib import asynccontextmanager

from app.core.redis_client import get_redis, make_key

logger = logging.getLogger(__name__)

SESSION_TTL_SECONDS = 1800   # 活跃会话 30 分钟续期（文档 05e）
LOCK_TTL_SECONDS = 10        # 单轮并发排他锁 10 秒（文档 05e: dep:lock:session:{uid}:{biz}）
MAX_ACTIVE_SESSIONS = 2      # 同一用户最多挂起 2 个未结事务（文档 07a04）

# Lua 原子释放锁：只删除 value 匹配当前 token 的锁，严禁直接 DEL
UNLOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


class SessionLimitExceededError(RuntimeError):
    """用户同时挂起的未结业务数超过上限（2 个）。"""


class SessionBusyError(RuntimeError):
    """同一用户的同一业务正在处理中，触发并发互斥保护。"""


class HermesSessionRegistry:
    """管理 {user_id}:{business_code}:{instance_id} 的生命周期与并发排他锁。"""

    def __init__(self) -> None:
        # 当 Redis 不可用或离线单测时的内存降级存储
        self._mem_sessions: dict[int, dict[str, str]] = {}
        self._mem_locks: set[str] = set()

    def _sessions_key(self, user_id: int) -> str:
        return make_key("sess", "active_biz", str(user_id))

    def _lock_key(self, user_id: int, business_code: str) -> str:
        return make_key("lock", "session", str(user_id), business_code)

    async def resolve_or_create(self, user_id: int, business_code: str) -> str:
        """获取或新建权威 thread_id，格式严格为 {user_id}:{business_code}:{instance_id}。"""
        redis = get_redis()
        if redis is not None:
            key = self._sessions_key(user_id)
            existing = await redis.hget(key, business_code)
            if existing:
                await redis.expire(key, SESSION_TTL_SECONDS)
                return existing

            active_map = await redis.hgetall(key)
            if len(active_map) >= MAX_ACTIVE_SESSIONS:
                raise SessionLimitExceededError(
                    f"您当前已有 {len(active_map)} 个待办流程进行中（{list(active_map.keys())}），"
                    f"请先完成或取消其中一个后再发起新事务。"
                )

            thread_id = f"{user_id}:{business_code}:{uuid.uuid4().hex[:8]}"
            await redis.hset(key, business_code, thread_id)
            await redis.expire(key, SESSION_TTL_SECONDS)
            return thread_id

        # Redis 降级路径
        user_map = self._mem_sessions.setdefault(user_id, {})
        if business_code in user_map:
            return user_map[business_code]
        if len(user_map) >= MAX_ACTIVE_SESSIONS:
            raise SessionLimitExceededError(
                f"您当前已有 {len(user_map)} 个待办流程进行中，请先完成或取消其中一个。"
            )
        thread_id = f"{user_id}:{business_code}:{uuid.uuid4().hex[:8]}"
        user_map[business_code] = thread_id
        return thread_id

    async def close_session(self, user_id: int, business_code: str) -> None:
        """业务终态完成或取消时，释放该业务的挂起会话槽位。"""
        redis = get_redis()
        if redis is not None:
            await redis.hdel(self._sessions_key(user_id), business_code)
            return
        self._mem_sessions.get(user_id, {}).pop(business_code, None)

    @asynccontextmanager
    async def acquire_lock(self, user_id: int, business_code: str):
        """获取会话级分布式排他锁，防止多端同时发消息造成状态机踩踏。"""
        lock_key = self._lock_key(user_id, business_code)
        token = uuid.uuid4().hex
        redis = get_redis()

        if redis is not None:
            acquired = await redis.set(lock_key, token, nx=True, ex=LOCK_TTL_SECONDS)
            if not acquired:
                raise SessionBusyError("您的上一条指令正在处理中，请稍候片刻再试。")
            try:
                yield
            finally:
                try:
                    await redis.eval(UNLOCK_LUA, 1, lock_key, token)
                except Exception as exc:
                    logger.warning("释放分布式锁失败 (key=%s): %s", lock_key, exc)
            return

        # 内存降级锁
        if lock_key in self._mem_locks:
            raise SessionBusyError("您的上一条指令正在处理中，请稍候片刻再试。")
        self._mem_locks.add(lock_key)
        try:
            yield
        finally:
            self._mem_locks.discard(lock_key)