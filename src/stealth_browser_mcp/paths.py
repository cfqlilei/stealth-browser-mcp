"""Default locations for files the server reads and writes."""

import os
import re
import sys
from pathlib import Path
from typing import Optional

APP_NAME = "stealth-browser-mcp"
DATA_DIR_ENV = "STEALTH_BROWSER_MCP_DATA_DIR"
PACKAGE_DIR = Path(__file__).resolve().parent
PROFILE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def source_checkout_root() -> Optional[Path]:
    """
    Return the repository root when running from a source checkout.

    Returns:
        Optional[Path]: Repository root, or None for an installed package.
    """
    root = PACKAGE_DIR.parent.parent
    if PACKAGE_DIR.parent.name == "src" and (root / "pyproject.toml").is_file():
        return root
    return None


def user_data_dir() -> Path:
    """
    Return the per-user data directory for this platform.

    Returns:
        Path: LOCALAPPDATA on Windows, Application Support on macOS, and
        XDG_DATA_HOME or ~/.local/share elsewhere, joined with the app name.
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / APP_NAME


def data_dir() -> Path:
    """
    Return the directory for generated files such as element clones.

    STEALTH_BROWSER_MCP_DATA_DIR wins when set. A source checkout uses the
    repository root, and an installed package uses the per-user data directory.

    Returns:
        Path: Absolute data directory.
    """
    configured = os.getenv(DATA_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return source_checkout_root() or user_data_dir()


def clone_output_dir() -> Path:
    """
    Return the directory for element clone and large response files.

    Returns:
        Path: data_dir() joined with element_clones.
    """
    return data_dir() / "element_clones"


def profiles_root() -> Path:
    """
    返回持久化浏览器 profile 的根目录。

    Returns:
        Path: data_dir() 下的 profiles 目录。
    """
    return data_dir() / "profiles"


def resolve_profile_dir(profile_name: str) -> Path:
    """
    校验 profile 名称并返回其在 profiles_root 下的目录。

    本函数不创建目录，目录由浏览器启动流程负责创建。

    Args:
        profile_name: 需匹配 PROFILE_NAME_PATTERN 的名称。

    Returns:
        Path: profiles_root() 下的 profile 目录。

    Raises:
        ValueError: 名称未通过校验时抛出。
    """
    if not PROFILE_NAME_PATTERN.fullmatch(profile_name or ""):
        raise ValueError(
            "profile_name 只能包含字母、数字、点、下划线和连字符，"
            "且以字母或数字开头，长度 1-64"
        )
    return profiles_root() / profile_name


def default_upload_root() -> Path:
    """
    Return the default directory that file_upload may read from.

    A source checkout keeps the repository root. An installed package uses an
    uploads folder in the data directory, created on first use, so the default
    never points at the interpreter's install location.

    Returns:
        Path: Existing upload root directory.
    """
    root = source_checkout_root()
    if root is not None:
        return root
    uploads = data_dir() / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    return uploads
