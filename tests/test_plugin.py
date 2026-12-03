import asyncio
import importlib.util
import logging
import sys
import tomllib
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from maibot_sdk.config_widgets import ConfigWidgetSnapshot

ROOT = Path(__file__).resolve().parents[1]
# 按 MaiBot Runner 的包入口规则导入，覆盖带连字符的安装目录。
spec = importlib.util.spec_from_file_location(
    "bell_test_plugin", ROOT / "plugin.py", submodule_search_locations=[str(ROOT)]
)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


class TestPlugin(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = module.create_plugin()
        self.plugin._set_context(SimpleNamespace(logger=logging.getLogger("test_bell")))
        self.config = tomllib.loads((ROOT / "config.example.toml").read_text())
        self.plugin.set_plugin_config(self.config)
        self.addAsyncCleanup(self.plugin.on_unload)

    async def test_existing_config_gets_default_cooldown(self):
        del self.config["plugin"]["notify_cooldown_seconds"]
        self.plugin.set_plugin_config(self.config)
        self.assertEqual(self.plugin.config.plugin.notify_cooldown_seconds, 300)

    async def test_widget_no_channels_or_unknown_action(self):
        await self.plugin.on_load()
        schema = self.plugin.get_webui_config_schema()["runtime_widgets"]
        states = await self.plugin.get_config_widget_state()
        snapshot = ConfigWidgetSnapshot(widgets=schema, states=states)
        self.assertEqual(
            next(w.label for w in snapshot.widgets if w.kind == "action"),
            "发送测试通知",
        )
        self.assertTrue(states["send_test"].disabled)
        self.assertIn("至少一个", states["test_result"].text)
        for action in ("test_result", "unknown", "send_test"):
            with self.assertRaises(ValueError):
                await self.plugin.on_config_widget_action(action)
        self.assertIsNone(self.plugin._test_task)

    async def test_widget_delivers_to_all_saved_channels_and_reports_failures(self):
        self.config["serverchan"]["sendkey"] = "SCTdemo"
        self.config["pushplus"]["token"] = "demo"
        self.config["feishu"]["webhook"] = (
            "https://open.feishu.cn/open-apis/bot/v2/hook/demo"
        )
        self.config["dingtalk"]["webhook"] = (
            "https://oapi.dingtalk.com/robot/send?access_token=demo"
        )
        self.config["bark"].update(device_key="demo", level="critical")
        self.plugin.set_plugin_config(self.config)
        await self.plugin.on_load()  # 测试推送不依赖启用 OneBot 监控项。
        replies = {
            "sctapi.ftqq.com": {"code": 0},
            "www.pushplus.plus": {"code": 200},
            "open.feishu.cn": {"code": 0},
            "oapi.dingtalk.com": {"errcode": 310000, "errmsg": "private-token"},
            "api.day.app": {"code": 200},
        }
        requests = []

        async def handler(request):
            host = request.match_info["host"]
            requests.append((host, await request.json()))
            return web.json_response(replies[host])

        app = web.Application()
        app.router.add_post("/{host}", handler)
        post = ClientSession.post
        async with TestServer(app) as server:

            def loopback_post(session, url, **kwargs):
                return post(session, server.make_url("/" + url.host), **kwargs)

            with patch.object(ClientSession, "post", loopback_post):
                await self.plugin.on_config_widget_action("send_test")
                await asyncio.wait_for(self.plugin._test_task, 2)
                states = await self.plugin.get_config_widget_state()
                self.assertEqual(states["test_result"].tone, "warning")
                self.assertIn("4/5", states["test_result"].text)
                self.assertIn("310000", states["test_result"].text)
                self.assertNotIn("private-token", states["test_result"].text)
                self.assertEqual(
                    Counter(host for host, _ in requests), dict.fromkeys(replies, 1)
                )
                self.assertEqual(dict(requests)["api.day.app"]["level"], "active")
                self.assertTrue(
                    all(
                        "测试通知" in str(body) and "麦麦掉线铃" in str(body)
                        for _, body in requests
                    )
                )
                # 保存后只测试仍启用的渠道；轮询与保存本身均不触发推送。
                for name in ("serverchan", "dingtalk", "bark", "pushplus"):
                    self.config[name] = {}
                self.plugin.set_plugin_config(self.config)
                await self.plugin.on_config_update("self", self.config, "2")
                requests.clear()
                await self.plugin.get_config_widget_state()
                self.assertFalse(requests)
                await self.plugin.on_config_widget_action("send_test")
                await asyncio.wait_for(self.plugin._test_task, 2)
                self.assertEqual([host for host, _ in requests], ["open.feishu.cn"])
                self.assertEqual(
                    (await self.plugin.get_config_widget_state())["test_result"].tone,
                    "success",
                )
        self.assertIsNone(self.plugin._task)
        self.assertFalse(self.plugin._states)

    async def test_widget_prevents_overlapping_tests_and_stops_on_unload(self):
        self.config["pushplus"]["token"] = "demo"
        self.plugin.set_plugin_config(self.config)
        await self.plugin.on_load()
        entered = asyncio.Event()
        sessions = []

        async def hold(session, *args, **kwargs):
            sessions.append(session)
            entered.set()
            await asyncio.Future()

        with patch.object(module.channels, "send", side_effect=hold):
            await self.plugin.on_config_widget_action("send_test")
            task = self.plugin._test_task
            await asyncio.wait_for(entered.wait(), 1)
            self.assertTrue(
                (await self.plugin.get_config_widget_state())["send_test"].disabled
            )
            with self.assertRaisesRegex(ValueError, "正在发送"):
                await self.plugin.on_config_widget_action("send_test")
            await self.plugin.on_unload()
            self.assertTrue(task.cancelled())
            self.assertEqual(len(sessions), 1)
            self.assertTrue(sessions[0].closed)

    async def test_example_matches_sdk_and_default_is_idle(self):
        self.assertEqual(self.config, self.plugin.build_default_config())
        schema = self.plugin.build_config_schema()["sections"]
        secrets = {
            ("feishu", "webhook"),
            ("feishu", "secret"),
            ("dingtalk", "webhook"),
            ("dingtalk", "secret"),
            ("pushplus", "token"),
            ("serverchan", "sendkey"),
            ("bark", "device_key"),
        }
        for section_name, section in schema.items():
            for name, field in section["fields"].items():
                if section_name == "plugin" and name in {"enabled", "config_version"}:
                    continue  # WebUI 隐藏宿主保留的开关与版本号
                # WebUI 的标题取 label，缺省时直接显示英文字段名。
                if (section_name, name) == ("monitor", "adapters"):
                    self.assertEqual(field["label"], "adapters")
                    self.assertEqual(
                        field["item_fields"]["name"]["label"], "适配器名称"
                    )
                else:
                    self.assertNotEqual(field["label"], name, (section_name, name))
                widget = "password" if (section_name, name) in secrets else None
                self.assertEqual(
                    field["ui_type"] == "password", widget == "password", name
                )
                for item, item_field in (field.get("item_fields") or {}).items():
                    self.assertNotEqual(item_field["label"], item, item)
        await self.plugin.on_load()
        self.assertIsNone(self.plugin._task)

    async def test_reload_retains_incident_and_cancels_old_worker(self):
        self.config["monitor"]["adapters"][0]["enabled"] = True
        self.config["pushplus"]["token"] = "demo"
        self.plugin.set_plugin_config(self.config)
        sessions = []
        started = asyncio.Event()

        async def hold(session, settings, adapter, state, logger):
            sessions.append(session)
            started.set()
            await asyncio.Future()

        with patch.object(module, "check", side_effect=hold):
            await self.plugin.on_load()
            await asyncio.wait_for(started.wait(), 1)
            old_task = self.plugin._task
            state = next(iter(self.plugin._states.values()))
            status_type = type(state.status)
            state.status = status_type.OFFLINE
            state.delivered["pushplus"] = status_type.OFFLINE
            state.offline_sent_at["pushplus"] = 12.0
            await self.plugin.on_config_update("model", {}, "")
            self.assertIs(self.plugin._task, old_task)
            started.clear()
            self.config["plugin"]["interval_seconds"] = 5
            self.plugin.set_plugin_config(self.config)
            await self.plugin.on_config_update("self", self.config, "v2")
            await asyncio.wait_for(started.wait(), 1)
            self.assertTrue(old_task.cancelled())
            self.assertTrue(sessions[0].closed)
            self.assertEqual(
                next(iter(self.plugin._states.values())).delivered,
                {"pushplus": status_type.OFFLINE},
            )
            self.assertEqual(state.offline_sent_at, {"pushplus": 12.0})
            self.config["pushplus"]["topic"] = "changed"
            self.plugin.set_plugin_config(self.config)
            await self.plugin.on_config_update("self", self.config, "v3")
            self.assertEqual(state.delivered, {})
            self.assertEqual(state.offline_sent_at, {})
            await self.plugin.on_unload()
            self.assertTrue(all(s.closed for s in sessions))
            self.assertIsNone(self.plugin._task)
