"""profile_name 多账号隔离的单元测试。

覆盖开发方案 TC-001 ~ TC-006：目录解析与名称校验、实例列表字段、互斥参数、
同 profile 活跃实例检测、默认行为不变、工具 schema 暴露范围。
"""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import nodriver as uc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fastmcp import Client

from stealth_browser_mcp import browser_manager, models, paths, server
from stealth_browser_mcp.persistent_storage import persistent_storage
from stealth_browser_mcp.session_scope import session_scope

DATA_DIR_ENV = "STEALTH_BROWSER_MCP_DATA_DIR"


def _accepts_null(schema):
    """判断 JSON Schema 片段是否允许 null（含 anyOf 分支）。"""
    if schema.get("type") == "null":
        return True
    return any(_accepts_null(option) for option in schema.get("anyOf", []))


def _load_tool_map():
    """通过 MCP 客户端取回全部工具定义，键为工具名。"""
    async def run():
        async with Client(server.mcp) as client:
            return {tool.name: tool for tool in await client.list_tools()}

    return asyncio.run(run())


class DataDirTestCase(unittest.TestCase):
    """为用例提供隔离的数据目录，结束后恢复原环境变量。"""

    def setUp(self):
        super().setUp()
        self._temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp_dir.cleanup)
        self._previous_data_dir = os.environ.get(DATA_DIR_ENV)
        os.environ[DATA_DIR_ENV] = self._temp_dir.name
        self.addCleanup(self._restore_data_dir_env)

    def _restore_data_dir_env(self):
        if self._previous_data_dir is None:
            os.environ.pop(DATA_DIR_ENV, None)
        else:
            os.environ[DATA_DIR_ENV] = self._previous_data_dir

    @property
    def data_root(self) -> Path:
        return Path(self._temp_dir.name).resolve()


class InstancePoolTestCase(unittest.TestCase):
    """隔离全局实例池与 spawn 锁，避免用例之间相互污染。"""

    def setUp(self):
        super().setUp()
        self.manager = server.browser_manager
        self._saved_instances = dict(self.manager._instances)
        self.manager._instances.clear()
        self._saved_spawn_locks = dict(self.manager._profile_spawn_locks)
        self.addCleanup(self._restore_instances)
        self.addCleanup(self._restore_spawn_locks)

    def _restore_instances(self):
        self.manager._instances.clear()
        self.manager._instances.update(self._saved_instances)

    def _restore_spawn_locks(self):
        self.manager._profile_spawn_locks.clear()
        self.manager._profile_spawn_locks.update(self._saved_spawn_locks)


class TestProfilePaths(DataDirTestCase):
    """TC-001：profile 目录解析与名称校验。"""

    def test_normal_name_resolves_under_profiles_root(self):
        self.assertEqual(
            paths.resolve_profile_dir("user-a"),
            self.data_root / "profiles" / "user-a",
        )
        # 解析本身不建目录，目录由浏览器启动流程创建
        self.assertFalse((self.data_root / "profiles").exists())

    def test_64_character_name_is_accepted(self):
        name = "a" * 64
        self.assertEqual(
            paths.resolve_profile_dir(name),
            self.data_root / "profiles" / name,
        )

    def test_65_character_name_is_rejected(self):
        with self.assertRaises(ValueError):
            paths.resolve_profile_dir("a" * 65)

    def test_dot_underscore_and_hyphen_are_allowed(self):
        for name in ("a.b", "a_b", "a-b", "user-a.1_2"):
            with self.subTest(name=name):
                self.assertEqual(
                    paths.resolve_profile_dir(name),
                    self.data_root / "profiles" / name,
                )

    def test_invalid_names_are_rejected_without_creating_directories(self):
        invalid_names = ["../x", "/etc/x", "a/b", "", "a b", "中文", "a\\b", ".."]
        for name in invalid_names:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    paths.resolve_profile_dir(name)
                self.assertFalse((self.data_root / "profiles").exists())


class TestSpawnUserDataDir(DataDirTestCase):
    """TC-003：profile_name 与显式目录互斥校验。"""

    def test_profile_only_returns_resolved_directory(self):
        options = models.BrowserOptions(profile_name="user-a")
        self.assertEqual(
            browser_manager.resolve_spawn_user_data_dir(options),
            str(self.data_root / "profiles" / "user-a"),
        )

    def test_no_profile_returns_none_user_data_dir(self):
        options = models.BrowserOptions()
        self.assertIsNone(browser_manager.resolve_spawn_user_data_dir(options))

    def test_no_profile_returns_given_user_data_dir(self):
        options = models.BrowserOptions(user_data_dir="/var/tmp/explicit-profile")
        self.assertEqual(
            browser_manager.resolve_spawn_user_data_dir(options),
            "/var/tmp/explicit-profile",
        )

    def test_profile_with_user_data_dir_is_rejected(self):
        options = models.BrowserOptions(
            profile_name="user-a",
            user_data_dir="/var/tmp/explicit-profile",
        )
        with self.assertRaises(ValueError):
            browser_manager.resolve_spawn_user_data_dir(options)

    def test_profile_with_user_data_dir_argument_is_rejected(self):
        for browser_args in (
            ["--user-data-dir", "/var/tmp/explicit-profile"],
            ["--user-data-dir=/var/tmp/explicit-profile"],
        ):
            with self.subTest(browser_args=browser_args):
                options = models.BrowserOptions(
                    profile_name="user-a",
                    browser_args=browser_args,
                )
                with self.assertRaises(ValueError):
                    browser_manager.resolve_spawn_user_data_dir(options)


class TestProfileInstanceLookup(InstancePoolTestCase):
    """TC-004：同 profile 活跃实例检测。"""

    def _inject_instance(self, instance_id, profile_name):
        self.manager._instances[instance_id] = {
            "instance": models.BrowserInstance(
                instance_id=instance_id, profile_name=profile_name
            ),
            "options": models.BrowserOptions(profile_name=profile_name),
        }

    def test_matching_profile_returns_instance_id(self):
        self._inject_instance("instance-a", "user-a")
        self.assertEqual(
            asyncio.run(self.manager.find_active_instance_by_profile("user-a")),
            "instance-a",
        )

    def test_empty_pool_returns_none(self):
        self.assertIsNone(
            asyncio.run(self.manager.find_active_instance_by_profile("user-a"))
        )

    def test_other_profile_returns_none(self):
        self._inject_instance("instance-b", "user-b")
        self.assertIsNone(
            asyncio.run(self.manager.find_active_instance_by_profile("user-a"))
        )

    def test_removed_instance_returns_none(self):
        self._inject_instance("instance-a", "user-a")
        self.manager._instances.pop("instance-a")
        self.assertIsNone(
            asyncio.run(self.manager.find_active_instance_by_profile("user-a"))
        )

    def test_profile_spawn_lock_is_shared_per_profile(self):
        same_first = asyncio.run(self.manager._get_profile_spawn_lock("user-a"))
        same_second = asyncio.run(self.manager._get_profile_spawn_lock("user-a"))
        other = asyncio.run(self.manager._get_profile_spawn_lock("user-b"))
        # 同一 profile 复用同一把锁，不同 profile 互不阻塞
        self.assertIs(same_first, same_second)
        self.assertIsNot(same_first, other)


class TestProfileSpawnConflict(DataDirTestCase, InstancePoolTestCase):
    """TC-004：无会话作用域时同 profile 二次 spawn 报冲突，有作用域时复用实例。"""

    def _inject_instance(self, instance_id, profile_name):
        self.manager._instances[instance_id] = {
            "instance": models.BrowserInstance(
                instance_id=instance_id, profile_name=profile_name
            ),
            "options": models.BrowserOptions(profile_name=profile_name),
        }

    def test_conflicting_spawn_fails_before_launch(self):
        self._inject_instance("active-1", "user-a")
        instance_ids_before = set(self.manager._instances)
        with self.assertRaises(Exception) as caught:
            asyncio.run(
                self.manager.spawn_browser(models.BrowserOptions(profile_name="user-a"))
            )
        # 必须是冲突分支的显式异常，而不是启动流程抛出的其他错误
        self.assertEqual(type(caught.exception), Exception)
        self.assertEqual(
            str(caught.exception),
            "Profile 'user-a' already has an active instance: active-1",
        )
        # 冲突分支在 launch 之前返回：实例池与磁盘目录均不得变化
        self.assertEqual(set(self.manager._instances), instance_ids_before)
        self.assertFalse((self.data_root / "profiles").exists())

    def test_scoped_spawn_reuses_active_instance(self):
        """会话作用域内同 profile 复用既有实例，并为该会话绑定新 tab。"""
        self._inject_instance("active-1", "user-a")
        launch = mock.AsyncMock()
        open_scope_tab = mock.AsyncMock()
        with mock.patch.object(
            browser_manager,
            "resolve_spawn_user_data_dir",
            lambda options: "/tmp/fake-profile",
        ), mock.patch.object(
            self.manager, "_spawn_browser_with_user_data_dir", launch
        ), mock.patch.object(
            self.manager, "_open_scope_tab", open_scope_tab
        ):
            with session_scope("session-a"):
                instance, reused = asyncio.run(
                    self.manager.spawn_browser(
                        models.BrowserOptions(profile_name="user-a")
                    )
                )
        # 复用分支不启动 Chrome，只为调用会话新建 tab 绑定
        self.assertEqual(instance.instance_id, "active-1")
        self.assertTrue(reused)
        open_scope_tab.assert_awaited_once_with("active-1", "session-a")
        launch.assert_not_awaited()


class TestDefaultBehavior(unittest.TestCase):
    """TC-005：不传 profile_name 时默认行为不变。"""

    def test_no_profile_and_no_directory_returns_none(self):
        options = models.BrowserOptions()
        self.assertIsNone(browser_manager.resolve_spawn_user_data_dir(options))

    def test_no_profile_returns_given_directory(self):
        options = models.BrowserOptions(user_data_dir="/var/tmp/explicit-profile")
        self.assertEqual(
            browser_manager.resolve_spawn_user_data_dir(options),
            "/var/tmp/explicit-profile",
        )

    def test_user_data_dir_argument_is_not_intercepted_without_profile(self):
        for browser_args in (
            ["--user-data-dir", "/var/tmp/explicit-profile"],
            ["--user-data-dir=/var/tmp/explicit-profile"],
        ):
            with self.subTest(browser_args=browser_args):
                options = models.BrowserOptions(browser_args=browser_args)
                self.assertIsNone(
                    browser_manager.resolve_spawn_user_data_dir(options)
                )


class TestListInstances(InstancePoolTestCase):
    """TC-002：list_instances 每行返回 profile_name。"""

    def setUp(self):
        super().setUp()
        persistent_storage.clear_all()
        self.addCleanup(persistent_storage.clear_all)

    def _inject_active_instance(self, instance_id, profile_name):
        self.manager._instances[instance_id] = {
            "instance": models.BrowserInstance(
                instance_id=instance_id, profile_name=profile_name
            ),
            "options": models.BrowserOptions(profile_name=profile_name),
        }

    def _store_instance(self, instance_id, profile_name=None):
        data = {
            "state": "ready",
            "created_at": "2026-11-03T00:00:00",
            "current_url": "https://example.com",
            "title": "Stored",
        }
        if profile_name is not None:
            data["profile_name"] = profile_name
        persistent_storage.store_instance(instance_id, data)

    def _rows_by_id(self):
        # section_tool 装饰后模块属性是 FunctionTool，取回原始函数执行
        rows = asyncio.run(server.list_instances.fn())
        return {row["instance_id"]: row for row in rows}

    def test_active_instance_row_exposes_profile_name(self):
        self._inject_active_instance("active-1", "user-a")
        row = self._rows_by_id()["active-1"]
        self.assertEqual(row["source"], "active")
        self.assertEqual(row["profile_name"], "user-a")

    def test_stored_instance_row_exposes_profile_name(self):
        self._store_instance("stored-1", "user-b")
        row = self._rows_by_id()["stored-1"]
        self.assertEqual(row["source"], "stored")
        self.assertEqual(row["profile_name"], "user-b")

    def test_stored_instance_without_profile_field_returns_none(self):
        self._store_instance("stored-2")
        row = self._rows_by_id()["stored-2"]
        self.assertIsNone(row["profile_name"])

    def test_every_row_has_profile_name_key(self):
        self._inject_active_instance("active-1", "user-a")
        self._store_instance("stored-1", "user-b")
        self._store_instance("stored-2")
        for row in self._rows_by_id().values():
            with self.subTest(instance_id=row["instance_id"]):
                self.assertIn("profile_name", row)


class TestToolSchema(unittest.TestCase):
    """TC-006：仅 spawn_browser 暴露 profile_name。"""

    @staticmethod
    def _load_tools():
        return _load_tool_map()

    def test_spawn_browser_schema_exposes_nullable_profile_name(self):
        properties = self._load_tools()["spawn_browser"].inputSchema["properties"]
        self.assertIn("profile_name", properties)
        self.assertIsNone(properties["profile_name"].get("default"))
        self.assertTrue(_accepts_null(properties["profile_name"]))

    def test_other_tools_do_not_expose_profile_name(self):
        tools = self._load_tools()
        for tool_name in ("navigate", "click_element", "get_cookies"):
            with self.subTest(tool=tool_name):
                self.assertNotIn(
                    "profile_name", tools[tool_name].inputSchema.get("properties", {})
                )


class TestPersistentCookie(unittest.TestCase):
    """TC-009：set_cookie 支持 expires，让持久 profile 能保存跨会话 Cookie。"""

    def test_set_cookie_schema_exposes_nullable_expires(self):
        properties = _load_tool_map()["set_cookie"].inputSchema["properties"]
        self.assertIn("expires", properties)
        self.assertIsNone(properties["expires"].get("default"))
        self.assertTrue(_accepts_null(properties["expires"]))

    def _capture_cookie(self, **kwargs):
        """调用 set_cookie 工具，截获传给 CDP 层的 cookie 字典。"""
        captured = {}

        async def fake_set_cookie(tab, cookie):
            captured.update(cookie)
            return True

        async def fake_get_tab(instance_id):
            return object()

        with mock.patch.object(
            server.network_interceptor, "set_cookie", fake_set_cookie
        ), mock.patch.object(server.browser_manager, "get_tab", fake_get_tab):
            result = asyncio.run(server.set_cookie.fn("instance-1", **kwargs))
        return result, captured

    def test_expires_is_forwarded_as_time_since_epoch(self):
        result, cookie = self._capture_cookie(
            name="token", value="v1", url="https://example.com", expires=1799999999.0
        )
        self.assertTrue(result)
        # CDP 要求 expires 为 TimeSinceEpoch，纯 float 会在 to_json 时失败
        self.assertIsInstance(cookie["expires"], uc.cdp.network.TimeSinceEpoch)
        self.assertEqual(float(cookie["expires"]), 1799999999.0)

    def test_cookie_stays_session_cookie_without_expires(self):
        result, cookie = self._capture_cookie(
            name="token", value="v1", url="https://example.com"
        )
        self.assertTrue(result)
        self.assertNotIn("expires", cookie)


if __name__ == "__main__":
    unittest.main()
