"""会话作用域隔离的单元测试。

覆盖开发方案 TC-001 ~ TC-007 与 TC-011：会话 tab 解析、同实例双会话隔离、
重复 spawn 复用、close 释放语义、归属校验、按 tab 空闲回收、实例上限，以及
无会话头调用落在实例默认 tab。真实浏览器由 FakeBrowser/FakeTab 替代，用例
只验证会话作用域与实例生命周期逻辑。
"""

import asyncio
import hashlib
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stealth_browser_mcp import browser_manager as browser_manager_module
from stealth_browser_mcp import server
from stealth_browser_mcp.browser_manager import BrowserManager
from stealth_browser_mcp.models import BrowserInstance, BrowserOptions
from stealth_browser_mcp.session_scope import (
    DEFAULT_SCOPE,
    SESSION_HEADER,
    caller_session,
    scope_key,
    session_log_label,
    session_scope,
)

DATA_DIR_ENV = "STEALTH_BROWSER_MCP_DATA_DIR"


class FakeTab:
    """最小 tab 替身：支持导航事件、URL 查询与关闭。"""

    def __init__(self, browser, target_id, url="about:blank"):
        self.browser = browser
        self.target = SimpleNamespace(target_id=target_id, title="")
        self.handlers = {}
        self.url = url
        self.title = ""

    def __await__(self):
        if False:
            yield
        return self

    async def set_window_size(self, **kwargs):
        return None

    def add_handler(self, event_type, handler):
        self.handlers.setdefault(event_type, []).append(handler)

    async def send(self, command):
        """记录导航 URL，并立即触发已注册的页面事件。"""
        params = {}
        if hasattr(command, "__next__"):
            try:
                params = next(command).get("params", {})
            except StopIteration:
                params = {}
        url = params.get("url")
        if url:
            self.url = url
        for handlers in list(self.handlers.values()):
            for handler in list(handlers):
                handler(None)
        return None

    async def evaluate(self, expression, *args, **kwargs):
        if "location.href" in expression:
            return self.url
        if "document.title" in expression:
            return self.title
        return None

    async def close(self):
        if self in self.browser._tabs:
            self.browser._tabs.remove(self)


class FakeBrowser:
    """最小浏览器替身：维护 tab 列表并支持新建 tab。"""

    def __init__(self):
        self._tabs = []
        self.created = 0
        self.config = None
        self.main_tab = self.new_tab()

    @property
    def tabs(self):
        return self._tabs

    @property
    def targets(self):
        return self._tabs

    def new_tab(self, url="about:blank"):
        self.created += 1
        tab = FakeTab(self, f"tab-{self.created}", url=url)
        self._tabs.append(tab)
        return tab

    async def get(self, url, new_tab=False, new_window=False):
        return self.new_tab(url)

    async def update_targets(self):
        return None


async def _fake_launch_browser(config):
    """替代真实 Chrome 启动，返回 FakeBrowser。"""
    return FakeBrowser()


class ManagerTestCase(unittest.TestCase):
    """提供隔离的数据目录与可打补丁的 spawn 启动链路。"""

    def setUp(self):
        super().setUp()
        self._temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp_dir.cleanup)
        self._previous_data_dir = os.environ.get(DATA_DIR_ENV)
        os.environ[DATA_DIR_ENV] = self._temp_dir.name
        self.addCleanup(self._restore_data_dir_env)

        self.manager = BrowserManager()
        for patch in (
            mock.patch.object(
                browser_manager_module,
                "resolve_spawn_user_data_dir",
                lambda options: "/tmp/stealth-fake-profile",
            ),
            mock.patch.object(
                browser_manager_module,
                "check_browser_executable",
                lambda: "/usr/bin/fake-chrome",
            ),
            mock.patch.object(
                browser_manager_module,
                "launch_browser",
                _fake_launch_browser,
            ),
            mock.patch.object(browser_manager_module, "MAX_BROWSER_INSTANCES", 5),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _restore_data_dir_env(self):
        if self._previous_data_dir is None:
            os.environ.pop(DATA_DIR_ENV, None)
        else:
            os.environ[DATA_DIR_ENV] = self._previous_data_dir

    def install_instance(self, browser=None, tabs=None, activity=None, navigation=None):
        """注入一个已登记实例，默认不带任何会话绑定。"""
        browser = browser or FakeBrowser()
        default_tab = browser.tabs[0]
        self.manager._instances["i"] = {
            "browser": browser,
            "tab": default_tab,
            "tabs": dict(tabs or {}),
            "tab_activity": dict(activity or {}),
            "navigation_count": dict(navigation or {}),
            "instance": BrowserInstance(instance_id="i"),
            "options": BrowserOptions(),
            "init_scripts": [],
            "configured_tabs": set(),
            "idle_timeout_seconds": 60,
        }
        return self.manager._instances["i"]


class SessionScopeModuleTests(ManagerTestCase):
    """会话作用域基础语义：上下文读写与日志摘要。"""

    def test_default_scope_without_header(self):
        self.assertIsNone(caller_session())
        self.assertEqual(scope_key(), DEFAULT_SCOPE)

    def test_session_scope_sets_and_restores_context(self):
        with session_scope("session-a"):
            self.assertEqual(caller_session(), "session-a")
            self.assertEqual(scope_key(), "session-a")
            with session_scope("session-b"):
                self.assertEqual(caller_session(), "session-b")
            self.assertEqual(caller_session(), "session-a")
        self.assertIsNone(caller_session())

    def test_session_log_label_is_h8_digest(self):
        session_id = "12345678-1234-1234-1234-1234567890ab"
        label = session_log_label(session_id)
        self.assertEqual(label, hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:8])
        self.assertEqual(len(label), 8)
        self.assertNotIn(session_id[:8], label)

    def test_middleware_reads_session_header(self):
        seen = {}

        async def call_next(context):
            seen["session"] = caller_session()
            return "ok"

        middleware = server.SessionScopeMiddleware()
        with mock.patch.object(
            server, "get_http_headers", return_value={SESSION_HEADER: "session-a"}
        ):
            result = asyncio.run(middleware.on_call_tool(None, call_next))

        self.assertEqual(result, "ok")
        self.assertEqual(seen["session"], "session-a")
        self.assertIsNone(caller_session())

    def test_client_session_end_keeps_instances(self):
        """TC-014：MCP 客户端会话结束不得关闭实例（模型每轮一次连接，断开不等于用户收尾）。"""
        data = self.install_instance()

        async def run():
            # lifespan 用的是 server 模块级 manager，这里替换成本用例的隔离实例
            with mock.patch.object(server, "browser_manager", self.manager):
                async with server.app_lifespan(None):
                    pass
            return self.manager._instances.get("i")

        self.assertIs(asyncio.run(run()), data)
        self.assertNotEqual(data["instance"].state.value, "closed")


class TabResolutionTests(ManagerTestCase):
    """TC-001：会话作用域解析 tab。"""

    def test_first_call_opens_and_binds_own_tab(self):
        data = self.install_instance()
        default_target = data["tab"].target.target_id

        with session_scope("session-a"):
            tab = asyncio.run(self.manager.get_tab("i"))

        self.assertIsNotNone(tab)
        self.assertNotEqual(tab.target.target_id, default_target)
        self.assertIs(data["tabs"]["session-a"], tab)
        self.assertEqual(data["browser"].created, 2)

    def test_same_session_reuses_bound_tab(self):
        self.install_instance()
        with session_scope("session-a"):
            first = asyncio.run(self.manager.get_tab("i"))
            created_after_first = self.manager._instances["i"]["browser"].created
            second = asyncio.run(self.manager.get_tab("i"))

        self.assertIs(first, second)
        self.assertEqual(
            self.manager._instances["i"]["browser"].created, created_after_first
        )

    def test_unknown_instance_is_not_found(self):
        self.assertIsNone(asyncio.run(self.manager.get_tab("missing")))
        with session_scope("session-a"):
            with self.assertRaises(Exception) as caught:
                asyncio.run(self.manager.navigate("missing", "https://example.com"))
        self.assertIn("Instance not found: missing", str(caught.exception))

    def test_concurrent_calls_in_one_session_share_one_tab(self):
        """TC-001-2 并发边界：同会话并发调用只建一个 tab，不留孤儿 tab。"""
        data = self.install_instance()
        # 真实 CDP 建 tab 必然让出事件循环，替身默认不 await，这里显式让出以放大并发窗口
        original_get = data["browser"].get

        async def yielding_get(url, new_tab=False, new_window=False):
            await asyncio.sleep(0)
            return await original_get(url, new_tab=new_tab, new_window=new_window)

        data["browser"].get = yielding_get

        async def run():
            with session_scope("session-a"):
                return await asyncio.gather(
                    self.manager.get_tab("i"),
                    self.manager.get_tab("i"),
                    self.manager.get_tab("i"),
                )

        tabs = asyncio.run(run())
        self.assertEqual({id(tab) for tab in tabs}, {id(data["tabs"]["session-a"])})
        # 默认 tab 之外只应多出一个 tab（同会话共享），不是三个
        self.assertEqual(data["browser"].created, 2)


class TwoSessionIsolationTests(ManagerTestCase):
    """TC-002：同实例双会话 tab 隔离。"""

    def test_two_sessions_navigate_without_overwriting(self):
        self.install_instance()

        async def run():
            with session_scope("session-a"):
                await self.manager.navigate("i", "https://a.example/")
            with session_scope("session-d"):
                await self.manager.navigate("i", "https://d.example/")
            with session_scope("session-a"):
                tab_a = await self.manager.get_tab("i")
            with session_scope("session-d"):
                tab_d = await self.manager.get_tab("i")
            return tab_a, tab_d

        tab_a, tab_d = asyncio.run(run())
        self.assertNotEqual(tab_a.target.target_id, tab_d.target.target_id)
        self.assertEqual(tab_a.url, "https://a.example/")
        self.assertEqual(tab_d.url, "https://d.example/")

    def test_closed_session_tab_is_recreated(self):
        data = self.install_instance()

        async def run():
            with session_scope("session-a"):
                first = await self.manager.get_tab("i")
                await first.close()
                await self.manager.navigate("i", "https://a2.example/")
                return await self.manager.get_tab("i")

        tab = asyncio.run(run())
        self.assertIsNot(tab, data["tab"])
        self.assertEqual(tab.url, "https://a2.example/")
        self.assertIs(data["tabs"]["session-a"], tab)


class SpawnReuseTests(ManagerTestCase):
    """TC-003：同 profile 重复 spawn 复用实例。"""

    def test_second_spawn_reuses_instance_and_binds_tab(self):
        options = BrowserOptions(profile_name="user-a", headless=False, sandbox=False)

        async def run():
            with session_scope("session-a"):
                first, first_reused = await self.manager.spawn_browser(options)
                again, again_reused = await self.manager.spawn_browser(options)
                created = self.manager._instances[first.instance_id]["browser"].created
            with session_scope("session-d"):
                other, other_reused = await self.manager.spawn_browser(options)
            return first, first_reused, again, again_reused, other, other_reused, created

        (
            first,
            first_reused,
            again,
            again_reused,
            other,
            other_reused,
            created,
        ) = asyncio.run(run())

        self.assertFalse(first_reused)
        self.assertIs(again, first)
        self.assertTrue(again_reused)
        self.assertIs(other, first)
        self.assertTrue(other_reused)
        data = self.manager._instances[first.instance_id]
        # 同会话重复 spawn 不新建 tab（仍只有 spawn 时的初始 tab），新会话新增一个
        self.assertEqual(created, 1)
        self.assertEqual(data["browser"].created, 2)
        self.assertIn("session-a", data["tabs"])
        self.assertIn("session-d", data["tabs"])
        self.assertIsNot(data["tabs"]["session-a"], data["tabs"]["session-d"])

    def test_different_profile_spawns_new_instance(self):
        async def run():
            with session_scope("session-a"):
                first, _ = await self.manager.spawn_browser(
                    BrowserOptions(profile_name="user-a", headless=False, sandbox=False)
                )
                second, second_reused = await self.manager.spawn_browser(
                    BrowserOptions(profile_name="user-b", headless=False, sandbox=False)
                )
            return first, second, second_reused

        first, second, second_reused = asyncio.run(run())
        self.assertFalse(second_reused)
        self.assertNotEqual(first.instance_id, second.instance_id)

    def test_scopeless_spawn_keeps_conflict_error(self):
        options = BrowserOptions(profile_name="user-a", headless=False, sandbox=False)

        async def run():
            await self.manager.spawn_browser(options)
            await self.manager.spawn_browser(options)

        with self.assertRaises(Exception) as caught:
            asyncio.run(run())
        self.assertIn("already has an active instance", str(caught.exception))


class CloseReleaseTests(ManagerTestCase):
    """TC-004：close_instance 释放语义。"""

    def _spawn_two_sessions(self):
        options = BrowserOptions(profile_name="user-a", headless=False, sandbox=False)

        async def run():
            with session_scope("session-a"):
                first, _ = await self.manager.spawn_browser(options)
            with session_scope("session-d"):
                _, reused = await self.manager.spawn_browser(options)
            return first, reused

        return asyncio.run(run())

    def test_first_close_keeps_instance_for_other_session(self):
        first, reused = self._spawn_two_sessions()
        self.assertTrue(reused)
        instance_id = first.instance_id

        async def run():
            with session_scope("session-a"):
                return await self.manager.close_instance(instance_id)

        released, instance_closed = asyncio.run(run())
        self.assertTrue(released)
        self.assertFalse(instance_closed)
        self.assertIn(instance_id, self.manager._instances)
        self.assertNotIn("session-a", self.manager._instances[instance_id]["tabs"])

        async def other_session_tab():
            with session_scope("session-d"):
                return await self.manager.get_tab(instance_id)

        self.assertIsNotNone(asyncio.run(other_session_tab()))

    def test_last_close_stops_instance(self):
        first, _ = self._spawn_two_sessions()
        instance_id = first.instance_id

        async def run():
            with session_scope("session-a"):
                await self.manager.close_instance(instance_id)
            with session_scope("session-d"):
                return await self.manager.close_instance(instance_id)

        released, instance_closed = asyncio.run(run())
        self.assertTrue(released)
        self.assertTrue(instance_closed)
        self.assertNotIn(instance_id, self.manager._instances)

    def test_scopeless_close_stops_whole_instance(self):
        first, _ = self._spawn_two_sessions()
        released, instance_closed = asyncio.run(
            self.manager.close_instance(first.instance_id)
        )
        self.assertTrue(released)
        self.assertTrue(instance_closed)
        self.assertNotIn(first.instance_id, self.manager._instances)


class OwnershipTests(ManagerTestCase):
    """TC-005：归属校验。"""

    def test_close_other_session_instance_is_not_found(self):
        async def run():
            with session_scope("session-a"):
                instance, _ = await self.manager.spawn_browser(
                    BrowserOptions(profile_name="user-a", headless=False, sandbox=False)
                )
            return instance

        instance = asyncio.run(run())
        before = set(self.manager._instances)

        async def attempt():
            with session_scope("session-b"):
                await self.manager.close_instance(instance.instance_id)

        with self.assertRaises(Exception) as caught:
            asyncio.run(attempt())
        self.assertIn(f"Instance not found: {instance.instance_id}", str(caught.exception))
        self.assertEqual(set(self.manager._instances), before)
        self.assertIn("session-a", self.manager._instances[instance.instance_id]["tabs"])

    def test_list_instances_is_scoped_to_caller(self):
        inst_a = BrowserInstance(instance_id="inst-a", profile_name="user-a")
        inst_b = BrowserInstance(instance_id="inst-b", profile_name="user-b")
        stored = {
            "instances": {
                "stored-1": {
                    "instance_id": "stored-1",
                    "state": "ready",
                    "current_url": "https://example.com",
                    "title": "Stored",
                }
            }
        }

        with mock.patch.object(
            server.browser_manager,
            "list_instances",
            mock.AsyncMock(return_value=[inst_a, inst_b]),
        ), mock.patch.object(
            server.browser_manager,
            "instance_ids_for_scope",
            mock.AsyncMock(return_value={"inst-a"}),
        ), mock.patch.object(
            server.persistent_storage, "list_instances", lambda: stored
        ):
            with session_scope("session-a"):
                scoped_rows = asyncio.run(server.list_instances.fn())
            all_rows = asyncio.run(server.list_instances.fn())

        self.assertEqual([row["instance_id"] for row in scoped_rows], ["inst-a"])
        self.assertTrue(scoped_rows[0]["my_tab"])
        self.assertEqual(
            sorted(row["instance_id"] for row in all_rows), ["inst-a", "inst-b", "stored-1"]
        )
        self.assertTrue(all(row["my_tab"] is False for row in all_rows))


class NavigationRecycleTests(ManagerTestCase):
    """BROWSER_TAB_RECYCLE_NAVIGATIONS 按会话作用域计数与替换。"""

    def test_recycle_threshold_is_per_session(self):
        self.install_instance()
        self.manager._tab_recycle_navigations = 1

        async def run():
            with session_scope("session-a"):
                await self.manager.navigate("i", "https://a1.example/")
                first = await self.manager.get_tab("i")
                await self.manager.navigate("i", "https://a2.example/")
                second = await self.manager.get_tab("i")
            with session_scope("session-d"):
                d_tab = await self.manager.get_tab("i")
            return first, second, d_tab

        first, second, d_tab = asyncio.run(run())
        data = self.manager._instances["i"]
        # 会话 A 达到阈值后换 tab 并关闭旧 tab，会话 D 不受影响
        self.assertIsNot(first, second)
        self.assertNotIn(first, data["browser"].tabs)
        self.assertEqual(second.url, "https://a2.example/")
        self.assertEqual(data["navigation_count"]["session-d"], 0)
        self.assertIs(d_tab, data["tabs"]["session-d"])


class InstanceVisibilityTests(ManagerTestCase):
    """按会话作用域查询可见实例。"""

    def test_instance_ids_follow_session_bindings(self):
        self.install_instance()
        with session_scope("session-a"):
            asyncio.run(self.manager.get_tab("i"))
        self.assertEqual(
            asyncio.run(self.manager.instance_ids_for_scope("session-a")), {"i"}
        )
        self.assertEqual(
            asyncio.run(self.manager.instance_ids_for_scope("session-b")), set()
        )


class IdleReapTests(ManagerTestCase):
    """TC-006：按 tab 空闲回收。"""

    def test_default_idle_timeout_covers_ten_minute_session(self):
        """TC-016：默认空闲上限必须大于「用户挂着页面十分钟再回来」的间隔。"""
        self.assertGreater(browser_manager_module.BrowserManager.DEFAULT_IDLE_TIMEOUT_SECONDS, 600)

    def _install_two_sessions(self):
        browser = FakeBrowser()
        tab_a = browser.new_tab()
        tab_d = browser.new_tab()
        now = datetime.now()
        self.manager._instances["i"] = {
            "browser": browser,
            "tab": tab_a,
            "tabs": {"session-a": tab_a, "session-d": tab_d},
            "tab_activity": {
                "session-a": now - timedelta(seconds=120),
                "session-d": now,
            },
            "navigation_count": {"session-a": 0, "session-d": 0},
            "instance": BrowserInstance(instance_id="i"),
            "options": BrowserOptions(),
            "init_scripts": [],
            "configured_tabs": set(),
            "idle_timeout_seconds": 60,
        }
        return browser, tab_a, tab_d

    def test_only_idle_session_tab_is_reaped(self):
        browser, tab_a, tab_d = self._install_two_sessions()
        reaped = asyncio.run(self.manager.cleanup_inactive())
        self.assertEqual(reaped, 1)
        data = self.manager._instances["i"]
        self.assertNotIn("session-a", data["tabs"])
        self.assertNotIn(tab_a, browser.tabs)
        self.assertIn("session-d", data["tabs"])
        self.assertIn(tab_d, browser.tabs)

    def test_all_tabs_idle_closes_instance(self):
        self._install_two_sessions()
        now = datetime.now() - timedelta(seconds=120)
        self.manager._instances["i"]["tab_activity"] = {
            "session-a": now,
            "session-d": now,
        }
        reaped = asyncio.run(self.manager.cleanup_inactive())
        self.assertEqual(reaped, 2)
        self.assertNotIn("i", self.manager._instances)

    def test_zero_timeout_disables_reaping(self):
        browser, tab_a, tab_d = self._install_two_sessions()
        reaped = asyncio.run(self.manager.cleanup_inactive(timeout_seconds=0))
        self.assertEqual(reaped, 0)
        self.assertEqual(len(self.manager._instances["i"]["tabs"]), 2)
        self.assertIn(tab_a, browser.tabs)


class InstanceCapTests(ManagerTestCase):
    """TC-007：实例上限。"""

    def setUp(self):
        super().setUp()
        for patch in (
            mock.patch.object(browser_manager_module, "MAX_BROWSER_INSTANCES", 2),
            mock.patch.object(browser_manager_module, "INSTANCE_WAIT_POLL_SECONDS", 0.01),
            mock.patch.object(browser_manager_module, "INSTANCE_WAIT_TIMEOUT_SECONDS", 2.0),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def _options(name):
        return BrowserOptions(profile_name=name, headless=False, sandbox=False)

    def test_cap_waits_for_release_then_spawns(self):
        async def run():
            first, _ = await self.manager.spawn_browser(self._options("user-a"))
            await self.manager.spawn_browser(self._options("user-b"))
            pending = asyncio.create_task(self.manager.spawn_browser(self._options("user-c")))
            await asyncio.sleep(0.05)
            waiting = not pending.done()
            await self.manager.close_instance(first.instance_id)
            third, reused = await asyncio.wait_for(pending, 5)
            return waiting, third, reused

        waiting, third, reused = asyncio.run(run())
        self.assertTrue(waiting)
        self.assertFalse(reused)
        self.assertEqual(len(self.manager._instances), 2)

    def test_cap_timeout_raises_clear_error(self):
        with mock.patch.object(browser_manager_module, "INSTANCE_WAIT_TIMEOUT_SECONDS", 0.05):
            async def run():
                await self.manager.spawn_browser(self._options("user-a"))
                await self.manager.spawn_browser(self._options("user-b"))
                await self.manager.spawn_browser(self._options("user-c"))

            with self.assertRaises(Exception) as caught:
                asyncio.run(run())
        self.assertIn("等待浏览器实例释放超时", str(caught.exception))


class DefaultScopeTests(ManagerTestCase):
    """TC-011：无作用域调用落在实例默认 tab。"""

    def test_scopeless_get_tab_binds_default_tab(self):
        data = self.install_instance()
        tab = asyncio.run(self.manager.get_tab("i"))
        self.assertIs(tab, data["tab"])
        self.assertIs(data["tabs"][DEFAULT_SCOPE], data["tab"])

    def test_scopeless_get_tab_ignores_session_binding(self):
        browser = FakeBrowser()
        default_tab = browser.tabs[0]
        session_tab = browser.new_tab()
        self.manager._instances["i"] = {
            "browser": browser,
            "tab": default_tab,
            "tabs": {"session-a": session_tab},
            "tab_activity": {"session-a": datetime.now()},
            "navigation_count": {"session-a": 0},
            "instance": BrowserInstance(instance_id="i"),
            "options": BrowserOptions(),
            "init_scripts": [],
            "configured_tabs": set(),
        }

        tab = asyncio.run(self.manager.get_tab("i"))
        self.assertIs(tab, default_tab)
        self.assertIsNot(tab, session_tab)

    def test_scopeless_close_stops_instance(self):
        data = self.install_instance()
        released, instance_closed = asyncio.run(self.manager.close_instance("i"))
        self.assertTrue(released)
        self.assertTrue(instance_closed)
        self.assertNotIn("i", self.manager._instances)
        self.assertIs(data["instance"].state.value, "closed")


class ServerContractTests(ManagerTestCase):
    """spawn/close 工具响应的新契约字段。"""

    def test_spawn_response_exposes_reused(self):
        instance = BrowserInstance(instance_id="inst-1", profile_name="user-a")
        with mock.patch.object(
            server.browser_manager,
            "spawn_browser",
            mock.AsyncMock(return_value=(instance, True)),
        ), mock.patch.object(
            server.browser_manager,
            "get_spawn_diagnostics",
            mock.AsyncMock(return_value=None),
        ):
            result = asyncio.run(server.spawn_browser.fn(profile_name="user-a"))
        self.assertEqual(result["instance_id"], "inst-1")
        self.assertTrue(result["reused"])

    def test_close_response_exposes_release_fields(self):
        with mock.patch.object(
            server.browser_manager,
            "close_instance",
            mock.AsyncMock(return_value=(True, False)),
        ):
            result = asyncio.run(server.close_instance.fn("inst-1"))
        self.assertEqual(result, {"released": True, "instance_closed": False})


if __name__ == "__main__":
    unittest.main()
