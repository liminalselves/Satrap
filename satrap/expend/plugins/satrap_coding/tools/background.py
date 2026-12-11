"""后台工具记录的会话内调用者身份"""

from satrap.core.call_context import current_call_origin

BackgroundOwner = tuple[str | int, ...] | None


def background_owner() -> BackgroundOwner:
    """取得跨轮次可比较的调用者和路由代次, 所属会话由任务表隔离"""
    origin = current_call_origin()
    if origin is None:
        return None
    return (origin.adapter_id, origin.self_id, origin.chat_type, origin.chat_id,
            origin.actor_kind, origin.actor_id, origin.route_user_id, origin.conversation_kind,
            origin.conversation_id, origin.agent_route_generation, origin.group_route_generation)
