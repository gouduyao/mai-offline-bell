"""麦麦掉线铃的 MaiBot 插件入口。"""

import asyncio
from contextlib import suppress
from typing import ClassVar, cast

import aiohttp
from maibot_sdk import (
    CONFIG_RELOAD_SCOPE_SELF,
    ConfigWidget,
    ConfigWidgetState,
    MaiBotPlugin,
)

from .bell import channels
from .bell.config import Adapter, Settings
from .bell.monitor import Incident, check


class MaiOfflineBell(MaiBotPlugin):
    config_model = Settings
    config_widgets: ClassVar[list[ConfigWidget]] = [
        ConfigWidget(id="test_result", kind="status", label="通知测试"),
        ConfigWidget(id="send_test", kind="action", label="发送测试通知"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._task: asyncio.Task | None = None
        self._test_task: asyncio.Task[None] | None = None
        self._test_result: ConfigWidgetState | None = None
        self._states: dict[tuple[str, str], Incident] = {}
        self._settings: Settings | None = None
        self._loaded = False
        self._lock = asyncio.Lock()

    async def on_load(self) -> None:
        async with self._lock:
            self._loaded = True
            await self._configure()

    async def on_config_update(
        self, scope: str, config_data: dict, version: str
    ) -> None:
        async with self._lock:
            if self._loaded and scope == CONFIG_RELOAD_SCOPE_SELF:
                await self._configure()

    async def on_unload(self) -> None:
        async with self._lock:
            self._loaded = False
            if self._test_task is not None:
                self._test_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._test_task
                self._test_task = None
            self._test_result = None
            await self._stop()
            self._settings = None
            self._states.clear()

    async def get_config_widget_state(self) -> dict[str, ConfigWidgetState]:
        settings = self._settings
        disabled = True
        if not self._loaded or settings is None or not settings.plugin.enabled:
            result = ConfigWidgetState(text="启用插件后即可测试通知渠道。")
        elif not settings.destinations():
            result = ConfigWidgetState(text="请先配置并保存至少一个通知渠道。")
        else:
            disabled = self._test_task is not None and not self._test_task.done()
            result = self._test_result or ConfigWidgetState(
                text="点击按钮可测试已保存的通知渠道。"
            )
        return {
            "test_result": result,
            "send_test": ConfigWidgetState(disabled=disabled),
        }

    async def on_config_widget_action(self, action_id: str) -> None:
        if action_id != "send_test":
            raise ValueError("未知的配置页操作")
        settings = self._settings
        if not self._loaded or settings is None or not settings.plugin.enabled:
            raise ValueError("请先启用插件")
        if self._test_task is not None and not self._test_task.done():
            raise ValueError("测试通知正在发送")
        names = list(settings.destinations())
        if not names:
            raise ValueError("请先配置并保存至少一个通知渠道")
        self._test_result = ConfigWidgetState(
            text=f"正在向 {len(names)} 个渠道发送测试通知…"
        )
        self._test_task = asyncio.create_task(
            self._send_test(settings, names), name="mai-offline-bell-test"
        )

    async def _send_test(self, settings: Settings, names: list[str]) -> None:
        title = "【麦麦掉线铃】测试通知"
        body = f"麦麦掉线铃 · 测试通知\n机器人：{settings.plugin.bot_name}\n收到此消息表示该渠道的推送配置已生效。"
        try:
            timeout = aiohttp.ClientTimeout(total=settings.plugin.timeout_seconds)
            async with aiohttp.ClientSession(
                timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()
            ) as session:
                results = await asyncio.gather(
                    *(
                        channels.send(
                            session, name, settings, title, body, urgent=False
                        )
                        for name in names
                    ),
                    return_exceptions=True,
                )
        except Exception as exc:  # noqa: BLE001
            self._test_result = ConfigWidgetState(
                text=f"测试发送失败（{type(exc).__name__}）", tone="error"
            )
            return

        lines = []
        accepted = 0
        for name, result in zip(names, results, strict=True):
            label = getattr(settings, name).__ui_label__
            if result is None:
                accepted += 1
                lines.append(f"{label}：已受理")
            else:
                # PushError 仅含公开诊断，其他异常可能包含带密钥的 URL。
                reason = (
                    str(result)
                    if isinstance(result, channels.PushError)
                    else type(result).__name__
                )
                lines.append(f"{label}：失败（{reason}）")
        self._test_result = ConfigWidgetState(
            text="\n".join(
                [f"上次测试共有 {accepted}/{len(names)} 个渠道受理。", *lines]
            ),
            tone="success"
            if accepted == len(names)
            else "warning"
            if accepted
            else "error",
        )

    async def _stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _configure(self) -> None:
        await self._stop()
        settings = cast(Settings, self.config)
        previous, self._settings = self._settings, settings
        targets = {
            (a.name, a.ws_url): a for a in settings.monitor.adapters if a.enabled
        }
        destinations = settings.destinations()
        if not settings.plugin.enabled or not targets or not destinations:
            self._states.clear()
            self.ctx.logger.info(
                "麦麦掉线铃已待命。启用监控需要至少一个适配器和一个推送渠道。"
            )
            return

        self._states = {key: self._states.get(key, Incident()) for key in targets}
        # 配置热更新时只沿用目标未变的投递记录（PushPlus 群组、Bark 服务器也算目标）。
        unchanged = set()
        if previous:
            old = previous.destinations()
            unchanged = {
                name for name in destinations if old.get(name) == destinations[name]
            }
        for state in self._states.values():
            for recipients in (
                state.delivered,
                state.recovery_due,
                state.offline_sent_at,
            ):
                for channel in recipients.keys() - unchanged:
                    del recipients[channel]

        self._task = asyncio.create_task(
            self._run(settings, targets), name="mai-offline-bell"
        )
        self.ctx.logger.info(
            "麦麦掉线铃监控 %d 个适配器，渠道 %s", len(targets), ", ".join(destinations)
        )

    async def _run(
        self, settings: Settings, targets: dict[tuple[str, str], Adapter]
    ) -> None:
        timeout = aiohttp.ClientTimeout(total=settings.plugin.timeout_seconds)
        async with aiohttp.ClientSession(
            timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()
        ) as session:

            async def watch(adapter: Adapter, state: Incident) -> None:
                while True:
                    try:
                        delay = await check(
                            session, settings, adapter, state, self.ctx.logger
                        )
                    except Exception as exc:  # noqa: BLE001
                        # 保持其它适配器及后续轮次运行。URL 和服务端响应可能含有密钥。
                        self.ctx.logger.error(
                            "麦麦掉线铃本轮检查异常（%s）", type(exc).__name__
                        )
                        delay = settings.plugin.interval_seconds
                    await asyncio.sleep(delay)

            async with asyncio.TaskGroup() as group:
                for key, adapter in targets.items():
                    group.create_task(watch(adapter, self._states[key]))


def create_plugin() -> MaiOfflineBell:
    return MaiOfflineBell()
