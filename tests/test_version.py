#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线测试：qianji_cli.__version__ 与随包 skill 的 metadata.version 必须与
pyproject.toml 的 version 一致，且 skill 只保留包内一份源文件。
运行：python3 -m unittest discover -s tests -v"""
import os
import re
import sys
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

import qianji_cli  # noqa: E402

SKILL_PATH = os.path.join(ROOT, "qianji_cli", "skills", "qianji", "SKILL.md")


def _pyproject_version():
    path = os.path.join(ROOT, "pyproject.toml")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r'(?ms)^\[project\]\s*$.*?^version\s*=\s*"([^"]+)"', text)
    assert m, "pyproject.toml 未找到 [project] version"
    return m.group(1)


def _skill_version():
    with open(SKILL_PATH, encoding="utf-8") as f:
        text = f.read()
    parts = text.split("---", 2)
    assert len(parts) >= 3, "SKILL.md 缺少 YAML front matter"
    m = re.search(r'(?m)^\s+version:\s*"([^"]+)"\s*$', parts[1])
    assert m, "SKILL.md front matter 未找到 metadata.version"
    return m.group(1)


class VersionSyncTest(unittest.TestCase):
    def test_version_matches_pyproject(self):
        self.assertEqual(qianji_cli.__version__, _pyproject_version())

    def test_skill_version_matches_pyproject(self):
        self.assertEqual(_skill_version(), _pyproject_version())

    def test_skill_has_single_canonical_location(self):
        legacy = os.path.join(ROOT, "skills", "qianji", "SKILL.md")
        self.assertFalse(
            os.path.exists(legacy),
            "skill 只允许存在于 qianji_cli/skills/qianji/SKILL.md，避免双版本源",
        )
        self.assertTrue(os.path.isfile(SKILL_PATH))


if __name__ == "__main__":
    unittest.main()
