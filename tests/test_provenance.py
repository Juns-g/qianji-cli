#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Clean-room provenance and third-party notice regression checks."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ProvenanceTest(unittest.TestCase):
    def test_required_legal_and_provenance_files_are_packaged(self):
        for name in ("LICENSE", "PROVENANCE.md", "THIRD_PARTY_NOTICES.md"):
            self.assertTrue((ROOT / name).is_file(), name)
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        match = re.search(r'^license-files\s*=\s*\[(.*?)\]', pyproject, re.M)
        self.assertIsNotNone(match)
        for name in ("LICENSE", "PROVENANCE.md", "THIRD_PARTY_NOTICES.md"):
            self.assertIn(f'"{name}"', match.group(1))

    def test_third_party_mit_notice_is_preserved(self):
        notice = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("Copyright (c) 2026 ZhengJin", notice)
        self.assertIn("Permission is hereby granted", notice)
        self.assertIn("cloverstd/qianji-bridge", notice)
        self.assertIn("does not include or derive source code", notice)

    def test_clean_room_branch_has_no_apk_or_decompiled_code_markers(self):
        forbidden = re.compile(
            r"classes\d*\.dex|jadx|smali|反编译|反汇编|\bAPK\b", re.I)
        for relative in ("qianji_cli/client.py", "tests/test_client.py"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIsNone(forbidden.search(text), relative)

    def test_readme_no_longer_claims_unresolved_p0(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("P0 尚未解决", readme)
        self.assertIn("PROVENANCE.md", readme)
        self.assertIn("THIRD_PARTY_NOTICES.md", readme)


if __name__ == "__main__":
    unittest.main()
