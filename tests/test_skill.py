# -*- coding: utf-8 -*-
"""离线测试：随包 skill 的定位、打印、安装（link/copy）、状态与卸载，不访问上游。"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from qianji_cli import cli  # noqa: E402

SOURCE_DIR = ROOT / "qianji_cli" / "skills" / "qianji"


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class SkillCommandTest(unittest.TestCase):
    def test_skill_path_points_to_bundled_file(self):
        code, out, _ = _run(["skill", "path"])
        self.assertEqual(code, 0)
        path = Path(out.strip())
        self.assertTrue(path.is_file())
        self.assertEqual(path, SOURCE_DIR / "SKILL.md")

    def test_skill_print_outputs_front_matter(self):
        code, out, _ = _run(["skill", "print"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("---"))
        self.assertIn("name: qianji", out)
        self.assertIn("metadata:", out)

    @unittest.skipIf(os.name == "nt", "Windows 默认 copy")
    def test_skill_install_defaults_to_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = _run(["skill", "install", "--target", tmp])
            self.assertEqual(code, 0)
            dest = Path(tmp) / "qianji"
            self.assertTrue(dest.is_symlink())
            self.assertEqual(os.path.realpath(dest), os.path.realpath(SOURCE_DIR))
            self.assertIn("method: link", out)
            self.assertTrue((dest / "SKILL.md").is_file())
            meta = json.loads((Path(tmp) / ".qianji-skill.json").read_text())
            self.assertEqual(meta["qianji"]["method"], "link")

    def test_skill_install_copy_method(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = _run(["skill", "install", "--target", tmp, "--method", "copy"])
            self.assertEqual(code, 0)
            dest = Path(tmp) / "qianji"
            self.assertFalse(dest.is_symlink())
            self.assertTrue((dest / "SKILL.md").is_file())
            self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"),
                             (SOURCE_DIR / "SKILL.md").read_text(encoding="utf-8"))
            self.assertIn("method: copy", out)

    def test_skill_install_requires_force_to_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, _ = _run(["skill", "install", "--target", tmp])
            self.assertEqual(code, 0)
            code, _, err = _run(["skill", "install", "--target", tmp])
            self.assertNotEqual(code, 0)
            self.assertIn("SKILL_EXISTS", err)
            code, _, _ = _run(["skill", "install", "--target", tmp, "--force"])
            self.assertEqual(code, 0)

    def test_skill_install_respects_codex_home(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"CODEX_HOME": tmp}):
            code, _, _ = _run(["skill", "install"])
            self.assertEqual(code, 0)
            dest = Path(tmp) / "skills" / "qianji"
            self.assertTrue((dest / "SKILL.md").is_file())
            if os.name != "nt":
                self.assertTrue(dest.is_symlink())

    def test_skill_install_target_overrides_codex_home(self):
        with tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as target, \
                mock.patch.dict(os.environ, {"CODEX_HOME": home}):
            code, _, _ = _run(["skill", "install", "--target", target])
            self.assertEqual(code, 0)
            self.assertTrue((Path(target) / "qianji" / "SKILL.md").is_file())
            self.assertFalse((Path(home) / "skills").exists())

    def test_skill_auto_falls_back_to_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cli.os, "symlink",
                                   side_effect=OSError(1, "Operation not permitted")):
                code, out, err = _run(["skill", "install", "--target", tmp])
            self.assertEqual(code, 0)
            self.assertIn("SKILL_LINK_UNAVAILABLE", err)
            self.assertIn("method: copy", out)
            self.assertFalse((Path(tmp) / "qianji").is_symlink())

    def test_skill_forced_link_reports_unsupported(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cli.os, "symlink",
                                   side_effect=OSError(1, "Operation not permitted")):
                code, _, err = _run(
                    ["skill", "install", "--target", tmp, "--method", "link"])
            self.assertEqual(code, 1)
            self.assertIn("SKILL_LINK_UNSUPPORTED", err)
            self.assertFalse((Path(tmp) / "qianji").exists())

    def test_skill_status_reports_dangling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing-source"
            os.symlink(str(missing), str(root / "qianji"), target_is_directory=True)
            (root / ".qianji-skill.json").write_text(json.dumps({
                "qianji": {"method": "link", "source": str(missing)}
            }), encoding="utf-8")
            code, out, _ = _run(["skill", "status", "--target", tmp])
            self.assertEqual(code, 1)
            self.assertIn("managed_link_dangling", out)
            # --force 可修复悬空链
            code, _, _ = _run(["skill", "install", "--target", tmp, "--force"])
            self.assertEqual(code, 0)

    def test_skill_status_detects_modified_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, _ = _run(["skill", "install", "--target", tmp, "--method", "copy"])
            self.assertEqual(code, 0)
            dest = Path(tmp) / "qianji" / "SKILL.md"
            dest.write_text(dest.read_text(encoding="utf-8") + "\nmodified\n",
                            encoding="utf-8")
            code, out, _ = _run(["skill", "status", "--target", tmp])
            self.assertEqual(code, 0)
            self.assertIn("sha256_match: false", out)

    def test_skill_uninstall_removes_managed_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, _ = _run(["skill", "install", "--target", tmp])
            self.assertEqual(code, 0)
            code, out, _ = _run(["skill", "uninstall", "--target", tmp])
            self.assertEqual(code, 0)
            self.assertIn("已移除", out)
            self.assertFalse(os.path.lexists(Path(tmp) / "qianji"))
            self.assertFalse((Path(tmp) / ".qianji-skill.json").exists())

    def test_skill_uninstall_refuses_unmanaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            own = Path(tmp) / "qianji"
            own.mkdir()
            (own / "SKILL.md").write_text("mine", encoding="utf-8")
            code, _, err = _run(["skill", "uninstall", "--target", tmp])
            self.assertEqual(code, 1)
            self.assertIn("SKILL_UNMANAGED", err)
            self.assertTrue((own / "SKILL.md").is_file())

    def test_skill_force_backs_up_foreign_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            own = Path(tmp) / "qianji"
            own.mkdir()
            (own / "own.txt").write_text("keep me", encoding="utf-8")
            code, out, _ = _run(["skill", "install", "--target", tmp, "--force"])
            self.assertEqual(code, 0)
            self.assertIn("backup:", out)
            backups = list(Path(tmp).glob("qianji.backup-*"))
            self.assertEqual(len(backups), 1)
            self.assertTrue((backups[0] / "own.txt").is_file())

    def test_skill_invalid_method_exits_2(self):
        with self.assertRaises(SystemExit) as ctx:
            _run(["skill", "install", "--method", "nope"])
        self.assertEqual(ctx.exception.code, 2)

    def test_skill_ships_with_package(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("[tool.setuptools.package-data]", pyproject)
        self.assertIn('qianji_cli = ["skills/**/*.md"]', pyproject)


if __name__ == "__main__":
    unittest.main()
