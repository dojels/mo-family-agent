"""架构防退化测试。

这不是"追求某种教科书架构"的测试，而是给已经存在、正在偿还的债加一个**棘轮**：
  * 不许新增跨包依赖边（旧债在 baseline 里，清掉后同步调低）；
  * 不许新增模块级 import 循环；
  * 不许让已有的大文件继续长大，也不许新增超过 800 行的文件。

这样后续修 bug / 加功能时，架构不会一边重构、一边继续变差。
"""

from __future__ import annotations

import ast
import json
import unittest
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LA = ROOT / "la"
BASELINE_PATH = Path(__file__).resolve().parent / "architecture_baseline.json"
BASELINE = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))

#: la/domain 下这些子包各自算一个独立模块组，其余按"la.xxx"分组。
DOMAIN_SUBPACKAGES = frozenset({
    "services", "schemas", "study", "calendars", "health",
    "importers", "routers", "notes",
})


def module_of(path: Path) -> str:
    """la/agent/session.py -> la.agent.session；la/domain/__init__.py -> la.domain。"""
    rel = path.relative_to(LA).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["la", *parts]) if parts else "la"


def package_of(module: str) -> str:
    """依赖边的粒度：顶层模块 + domain 的二级子包。"""
    parts = module.split(".")
    if len(parts) >= 3 and parts[1] == "domain" and parts[2] in DOMAIN_SUBPACKAGES:
        return ".".join(parts[:3])
    return ".".join(parts[:2]) if len(parts) > 1 else parts[0]


def python_files() -> list[Path]:
    return sorted(p for p in LA.rglob("*.py") if "__pycache__" not in p.parts)


def imports_of(path: Path, module: str) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                base = module.split(".")[:-node.level]
                target = ".".join(
                    base + (node.module.split(".") if node.module else [])
                )
            else:
                target = node.module or ""
            found.append(target)
        elif isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
    return [item for item in found if item == "la" or item.startswith("la.")]


def current_graph() -> tuple[set[tuple[str, str]], dict[str, set[str]]]:
    edges: set[tuple[str, str]] = set()
    graph: dict[str, set[str]] = defaultdict(set)
    for path in python_files():
        module = module_of(path)
        for target in imports_of(path, module):
            if target == module:
                continue
            source_pkg, target_pkg = package_of(module), package_of(target)
            if source_pkg != target_pkg:
                edges.add((source_pkg, target_pkg))
            graph[module].add(target)
    return edges, graph


def cycles_of(graph: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan 强连通分量；只返回 >1 个模块的环。"""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    components: list[list[str]] = []
    counter = 0

    def visit(node: str) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in graph.get(node, ()):
            if nxt not in index:
                visit(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            comp: list[str] = []
            while True:
                item = stack.pop()
                on_stack.remove(item)
                comp.append(item)
                if item == node:
                    break
            if len(comp) > 1:
                components.append(sorted(comp))

    for node in sorted(graph):
        if node not in index:
            visit(node)
    return sorted(components)


class ArchitectureRatchetTest(unittest.TestCase):
    def test_no_new_cross_package_dependency_edges(self) -> None:
        baseline = {tuple(pair) for pair in BASELINE["package_edges"]}
        current, _graph = current_graph()
        added = sorted(current - baseline)
        self.assertFalse(
            added,
            "新增了未登记的跨包依赖：" + "、".join(a + " -> " + b for a, b in added)
            + "。优先通过依赖注入/回调去掉反向依赖；确属必要且经过设计后，"
            "才更新 tests/architecture_baseline.json。",
        )

    def test_no_new_module_import_cycles(self) -> None:
        baseline = {tuple(cycle) for cycle in BASELINE["module_cycles"]}
        _edges, graph = current_graph()
        added = [cycle for cycle in cycles_of(graph) if tuple(cycle) not in baseline]
        self.assertFalse(
            added,
            "新增了模块级 import 循环：" + str(added)
            + "。循环会让模块无法独立加载/测试，优先把共享部分下沉或改为注入。",
        )

    def test_module_structure_does_not_grow(self) -> None:
        """文件行数棘轮：老的大文件不许继续长；新文件超过 800 行直接失败。"""
        threshold = int(BASELINE.get("line_budget_threshold", 800))
        budgets = dict(BASELINE.get("file_line_budgets") or {})
        over: list[str] = []
        for path in python_files():
            rel = path.as_posix().removeprefix(ROOT.as_posix() + "/")
            lines = len(path.read_text(encoding="utf-8-sig", errors="ignore").splitlines())
            cap = int(budgets.get(rel, threshold))
            if lines > cap:
                over.append(f"{rel}: {lines} > {cap}")
        self.assertFalse(
            over,
            "以下文件超出架构预算：" + "; ".join(over)
            + "。把新职责拆到新模块；拆分后请调低 baseline 里的预算。",
        )

    def test_no_new_manual_commits_in_domain_services(self) -> None:
        """事务棘轮：领域服务的新代码必须用 db.transaction()，不许再新增手写 commit。"""
        budgets = dict(BASELINE.get("direct_commit_budgets") or {})
        over: list[str] = []
        for path in sorted((LA / "domain" / "services").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            count = sum(
                1 for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "commit"
            )
            rel = path.as_posix().removeprefix(ROOT.as_posix() + "/")
            cap = int(budgets.get(rel, 0))
            if count > cap:
                over.append(f"{rel}: {count} > {cap}")
        self.assertFalse(
            over,
            "以下领域服务新增了手写 commit：" + "; ".join(over)
            + "。请改用 with db.transaction(self.conn)，把业务行/回执/outbox 放进同一事务。",
        )


if __name__ == "__main__":
    unittest.main()
