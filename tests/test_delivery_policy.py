"""交付物版本分组的领域规则。

微信里重复收到 v1/v2/v3 的回归根因在"每个版本都当成独立交付物"；这里把"什么算同一份"
从桥接层抽出来，Web / 微信 / CLI 之后都该复用这一份判据。
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from la.domain.delivery import delivery_key


def _artifact(*, name: str, meta: dict | None = None, label: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        id=name, name=name, label=label or name, meta=meta or {},
    )


class DeliveryKeyTest(unittest.TestCase):
    def test_same_html_title_versions_share_one_key(self) -> None:
        first = _artifact(
            name="page_运动回顾-v1.html",
            label="运动回顾",
            meta={"generator": "html_page", "title": "运动回顾", "version": 1},
        )
        later = _artifact(
            name="page_运动回顾-v4.html",
            label="运动回顾",
            meta={"generator": "html_page", "title": "运动回顾", "version": 4},
        )
        self.assertEqual(delivery_key(first, "运动回顾.html"), delivery_key(later, "运动回顾-v4.html"))

    def test_same_filename_rewrites_share_one_key(self) -> None:
        one = _artifact(name="20261214-100000-周报.md")
        two = _artifact(name="20261214-110000-周报.md")
        self.assertEqual(delivery_key(one, "周报.md"), delivery_key(two, "周报.md"))

    def test_version_suffix_variants_are_one_deliverable(self) -> None:
        names = ["周报.md", "周报-v2.md", "周报_v3.md", "周报 (4).md"]
        keys = {
            delivery_key(_artifact(name=name), name) for name in names
        }
        self.assertEqual(len(keys), 1, keys)

    def test_different_deliverables_never_collapse(self) -> None:
        report = _artifact(name="周报.md")
        details = _artifact(name="明细.md")
        self.assertNotEqual(delivery_key(report, "周报.md"), delivery_key(details, "明细.md"))

    def test_different_html_titles_stay_apart(self) -> None:
        one = _artifact(
            name="page_a-v2.html", label="A",
            meta={"generator": "html_page", "title": "A", "version": 2},
        )
        two = _artifact(
            name="page_b-v1.html", label="B",
            meta={"generator": "html_page", "title": "B", "version": 1},
        )
        self.assertNotEqual(delivery_key(one, one.name), delivery_key(two, two.name))


if __name__ == "__main__":
    unittest.main()
