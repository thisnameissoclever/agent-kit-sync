import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import ROOT

from agent_kit_sync import fsutil, startup_sections


class StartupFileTests(unittest.TestCase):
    def test_junction_attribute_and_missing_component(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            target = base / "junction" / "file"
            original = Path.lstat

            def fake(path):
                if path == base / "junction":
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
                return original(path)

            with mock.patch.object(Path, "lstat", fake):
                self.assertFalse(fsutil.inside_without_links(base, target))
            self.assertTrue(fsutil.inside_without_links(base, target))

    def test_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            try:
                (base / "link").symlink_to(base, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation unavailable")
            self.assertFalse(fsutil.inside_without_links(base, base / "link" / "file"))

    def test_copy_and_import_validate_contents(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            path = base / "profile" / "caller" / "module" / "file.md"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"Hello.\n")
            digest = fsutil.sha256(b"Hello.\n")
            entry = {"path": str(path), "hash": digest}
            self.assertEqual(startup_sections._read_copy(base, entry, "profile", "caller"), b"Hello.\n")
            entry.update(app="kit", kind="file")
            expanded, opaque = startup_sections._expand("@" + str(path) + "\n", {"copies": {"x": entry}})
            self.assertIn("Hello.", expanded)
            self.assertFalse(opaque)
            entry["hash"] = "wrong"
            self.assertIsNone(startup_sections._read_copy(base, entry, "profile", "caller"))
            self.assertTrue(startup_sections._expand("@" + str(path) + "\n", {"copies": {"x": entry}})[1])

    def test_nonregular_descriptor_is_never_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "file"
            path.write_bytes(b"text")
            with mock.patch.object(startup_sections.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFIFO)):
                self.assertIsNone(startup_sections._read_regular(str(path), fsutil.sha256(b"text")))

    def test_import_selection_respects_normalized_paths_and_fences(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "style.md"
            data = b"Words.\n@/nested.md\n"
            path.write_bytes(data)
            entry = {"path": str(path), "hash": fsutil.sha256(data), "app": "kit", "kind": "file"}
            index = {"copies": {"x": entry}}
            variant = str(path.parent) + "/style.md"
            expanded, opaque = startup_sections._expand("@" + variant + "\n", index)
            self.assertIn("Words.", expanded)
            self.assertTrue(opaque)
            example = "```\n@" + variant + "\n```\n"
            with mock.patch.object(startup_sections, "_read_regular", side_effect=AssertionError("read fenced import")):
                self.assertEqual(startup_sections._expand(example, index), (example, False))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO unavailable")
    def test_fifo_is_not_opened(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fifo"
            os.mkfifo(path)
            with mock.patch.object(startup_sections.os, "open", side_effect=AssertionError("opened FIFO")):
                self.assertIsNone(startup_sections._read_regular(str(path), "hash"))


if __name__ == "__main__":
    unittest.main()
