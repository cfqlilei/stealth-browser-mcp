"""profile 持久化集成测试与文档契约测试。

覆盖开发方案 TC-007（登录态跨实例保持）与 TC-008（README 与 .gitignore 同步）。
TC-007 需要本机存在 Chrome / Chromium / Edge，否则跳过并由验收矩阵标注阻塞。
"""

import asyncio
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stealth_browser_mcp import paths, server
from stealth_browser_mcp.platform_utils import check_browser_executable

DATA_DIR_ENV = "STEALTH_BROWSER_MCP_DATA_DIR"
BROWSER_AVAILABLE = check_browser_executable() is not None


@unittest.skipUnless(
    BROWSER_AVAILABLE,
    "本机无 Chrome / Chromium / Edge，TC-007 记为阻塞（AC-008）",
)
class TestProfilePersistence(unittest.TestCase):
    """TC-007：同名 profile 关闭后重开仍保留 Cookie 与目录。"""

    def test_cookie_survives_close_and_respawn(self):
        profile_name = f"tc007-{uuid.uuid4().hex[:8]}"
        previous_data_dir = os.environ.get(DATA_DIR_ENV)
        temp_dir = tempfile.TemporaryDirectory()
        os.environ[DATA_DIR_ENV] = temp_dir.name
        instance_ids = []
        try:
            first = asyncio.run(
                server.spawn_browser.fn(profile_name=profile_name, headless=True)
            )
            instance_ids.append(first["instance_id"])
            self.assertTrue(
                asyncio.run(
                    server.set_cookie.fn(
                        first["instance_id"],
                        name="tc007",
                        value="v1",
                        url="https://example.com",
                    )
                )
            )
            self.assertTrue(asyncio.run(server.close_instance.fn(first["instance_id"])))
            instance_ids.remove(first["instance_id"])

            profile_dir = paths.data_dir() / "profiles" / profile_name
            self.assertTrue(profile_dir.is_dir(), profile_dir)

            second = asyncio.run(
                server.spawn_browser.fn(profile_name=profile_name, headless=True)
            )
            instance_ids.append(second["instance_id"])
            cookies = asyncio.run(server.get_cookies.fn(second["instance_id"]))
            self.assertIn("tc007", {cookie.get("name") for cookie in cookies})
            self.assertTrue(asyncio.run(server.close_instance.fn(second["instance_id"])))
            instance_ids.remove(second["instance_id"])
        finally:
            for instance_id in instance_ids:
                try:
                    asyncio.run(server.close_instance.fn(instance_id))
                except Exception:
                    pass
            temp_dir.cleanup()
            if previous_data_dir is None:
                os.environ.pop(DATA_DIR_ENV, None)
            else:
                os.environ[DATA_DIR_ENV] = previous_data_dir


class TestDocsContract(unittest.TestCase):
    """TC-008：README 说明 profile_name，.gitignore 忽略 profiles 目录。"""

    def test_readme_documents_profile_name(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("profile_name", readme)

    def test_gitignore_ignores_profiles_directory(self):
        lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertTrue(
            any(line.startswith("profiles/") for line in lines),
            "缺少 profiles/ 忽略规则",
        )


if __name__ == "__main__":
    unittest.main()
