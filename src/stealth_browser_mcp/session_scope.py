"""会话作用域：从 MCP 请求头解析调用方会话，隔离实例内每个会话的 tab。

会话标识只用于区分调用方，不落库、不进日志；日志里只允许出现它的 h8 摘要。
"""

import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

SESSION_HEADER = "x-jianda-session"
DEFAULT_SCOPE = "__default__"

_caller_session: ContextVar[Optional[str]] = ContextVar("caller_session", default=None)


def caller_session() -> Optional[str]:
    """
    返回当前工具调用所属的会话标识。

    Returns:
        Optional[str]: 请求头带来的会话标识；无会话头（stdio 或直接调试）时为 None。
    """
    return _caller_session.get()


def scope_key() -> str:
    """
    返回实例 tab 表使用的会话作用域键。

    Returns:
        str: 有会话头时为其值，无会话头时为 DEFAULT_SCOPE。
    """
    return caller_session() or DEFAULT_SCOPE


@contextmanager
def session_scope(session_id: Optional[str]) -> Iterator[None]:
    """
    在一次工具调用期间设置调用方会话，退出时复原上一个值。

    Args:
        session_id (Optional[str]): 请求头带来的会话标识；None 表示无作用域调用。
    """
    value = session_id.strip() if isinstance(session_id, str) else None
    token = _caller_session.set(value or None)
    try:
        yield
    finally:
        _caller_session.reset(token)


def session_log_label(session_id: Optional[str] = None) -> str:
    """
    返回会话标识的 h8 摘要，日志与审计只允许使用它。

    Args:
        session_id (Optional[str]): 会话标识；None 表示取当前调用作用域。

    Returns:
        str: sha256 前 4 字节的 8 位小写十六进制；无会话时为 "-"。
    """
    value = session_id if session_id is not None else caller_session()
    if not value:
        return "-"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
