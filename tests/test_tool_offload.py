"""阻塞工具的工作线程卸载。

导出/网页/账单导入/文件抽取这些同步重活在主事件循环里跑时，Web 与微信会一起冻结。
这里验证：只有显式标了 offload 且注册表允许、才真的进工作线程；并且主循环能在
工具同步 sleep 期间继续运行。
"""

from __future__ import annotations

import asyncio
import threading
import time
import unittest

from la.base.phases import CircuitBreaker, PHASE_ANSWER
from la.tools.registry import RISK_LOW, ToolRegistry, ToolSpec


def _spec(
    name: str, handler, *, blocking: bool = True, offload: bool = True,
    timeout_ms: int = 1000, writes: bool = False,
) -> ToolSpec:
    return ToolSpec(
        name=name,
        description="探针",
        phase=PHASE_ANSWER,
        risk=RISK_LOW,
        timeout_ms=timeout_ms,
        handler=handler,
        writes=writes,
        blocking=blocking,
        offload=offload,
        params={"type": "object", "properties": {}},
    )


class ToolOffloadTest(unittest.IsolatedAsyncioTestCase):
    async def test_offload_runs_in_worker_and_keeps_loop_responsive(self) -> None:
        main_thread = threading.get_ident()
        seen_thread: list[int] = []
        entered = threading.Event()
        finished = threading.Event()

        async def slow(params):
            seen_thread.append(threading.get_ident())
            entered.set()
            time.sleep(0.2)
            finished.set()
            return {"value": 1}

        async def probe_loop():
            for _ in range(100):
                if entered.is_set() and not finished.is_set():
                    return True
                await asyncio.sleep(0.005)
            return False

        registry = ToolRegistry(offload_blocking=True)
        registry.register(_spec("slow", slow))
        result, overlapped = await asyncio.gather(
            registry.execute("slow", {}, breaker=CircuitBreaker(phase=PHASE_ANSWER)),
            probe_loop(),
        )
        self.assertTrue(result.ok, result.message)
        self.assertNotEqual(seen_thread[0], main_thread, "必须在工作线程执行")
        self.assertTrue(overlapped, "工具 sleep 期间主事件循环必须还能跑")

    async def test_without_permission_tool_stays_on_the_calling_thread(self) -> None:
        seen_thread: list[int] = []
        main_thread = threading.get_ident()

        async def slow(params):
            seen_thread.append(threading.get_ident())
            time.sleep(0.02)
            return {"value": 1}

        registry = ToolRegistry()  # 默认不允许卸载：CLI 的连接默认不能跨线程
        registry.register(_spec("slow", slow))
        result = await registry.execute(
            "slow", {}, breaker=CircuitBreaker(phase=PHASE_ANSWER)
        )
        self.assertTrue(result.ok, result.message)
        self.assertEqual(seen_thread[0], main_thread)

    async def test_unmarked_tool_stays_on_the_calling_thread_even_if_enabled(self) -> None:
        seen_thread: list[int] = []
        main_thread = threading.get_ident()

        async def quick(params):
            seen_thread.append(threading.get_ident())
            return {"value": 1}

        registry = ToolRegistry(offload_blocking=True)
        registry.register(_spec("quick", quick, offload=False))
        result = await registry.execute(
            "quick", {}, breaker=CircuitBreaker(phase=PHASE_ANSWER)
        )
        self.assertTrue(result.ok, result.message)
        self.assertEqual(seen_thread[0], main_thread)

    async def test_enable_method_unlocks_offload(self) -> None:
        seen_thread: list[int] = []

        async def slow(params):
            seen_thread.append(threading.get_ident())
            return {"value": 1}

        registry = ToolRegistry()
        registry.register(_spec("slow", slow))
        registry.enable_thread_offload()
        result = await registry.execute(
            "slow", {}, breaker=CircuitBreaker(phase=PHASE_ANSWER)
        )
        self.assertTrue(result.ok, result.message)
        self.assertNotEqual(seen_thread[0], threading.get_ident())

    async def test_offloaded_write_waits_to_finish_even_past_timeout(self) -> None:
        """写工具进线程后不能中途取消：超时要等它跑完再回，不能让后台继续改库。"""
        finished = False

        async def slow_write(params):
            nonlocal finished
            time.sleep(0.12)
            finished = True
            return {"written": True}

        registry = ToolRegistry(offload_blocking=True)
        registry.register(_spec(
            "slow_write", slow_write, timeout_ms=20, writes=True,
        ))
        result = await registry.execute(
            "slow_write", {}, breaker=CircuitBreaker(phase=PHASE_ANSWER)
        )
        self.assertTrue(result.ok, result.message)
        self.assertTrue(finished, "返回时写操作必须已经真正完成")


if __name__ == "__main__":
    unittest.main()
