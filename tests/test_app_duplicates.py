import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from duplicates import DuplicateError, DuplicateGroup, DuplicateResult
from scanner import FileEntry, ScanError, ScanResult

APP = Path(__file__).resolve().parents[1] / "app.py"


class DuplicateAppTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        database = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(database.cleanup)
        self.root = Path(folder.name).resolve()
        environment = patch.dict(
            os.environ, {"DISK_ANALYZER_DB": str(Path(database.name) / "history.duckdb")}
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.app = AppTest.from_file(str(APP), default_timeout=30).run()

    def result(self, *entries):
        return ScanResult(
            self.root, tuple(FileEntry(path, size, "") for path, size in entries), False
        )

    def submit(self, result):
        with patch("scanner.scan", return_value=result):
            self.app.text_input[0].set_value(str(self.root))
            self.app.button[0].click().run()
        self.assertFalse(self.app.exception)

    def found(self):
        group = DuplicateGroup(3, "a" * 64, ("a.txt", "sub/b.txt"))
        return DuplicateResult((group,), 3, 3, (), False)

    def metrics(self):
        return {metric.label: metric.value for metric in self.app.metric}

    def group_tables(self):
        return [table.value for table in self.app.dataframe if "그룹" in table.value]

    def test_hashing_waits_for_button_and_results_survive_navigation(self):
        result = self.result(("a.txt", 3), ("sub/b.txt", 3), ("different.txt", 3), ("unique", 4))
        with patch("duplicates.find_duplicates", return_value=self.found()) as find:
            self.submit(result)
            find.assert_not_called()
            self.app.button(key="find_duplicates").click().run()
            self.assertFalse(self.app.exception)
            find.assert_called_once()
            self.assertEqual(self.metrics()["중복 그룹"], "1개")
            self.assertEqual(self.metrics()["중복 파일"], "2개")
            table = self.group_tables()[0]
            self.assertEqual(table["파일"].tolist(), ["a.txt", "sub/b.txt"])
            self.app.session_state["current"] = "sub"
            self.app.run()
            self.assertFalse(self.app.exception)
            find.assert_called_once()
            self.assertEqual(self.group_tables()[0]["파일"].tolist(), ["a.txt", "sub/b.txt"])

    def test_no_size_candidates_disables_hashing(self):
        with patch("duplicates.find_duplicates") as find:
            self.submit(self.result(("a", 1), ("b", 2)))
            self.assertTrue(self.app.button(key="find_duplicates").disabled)
            find.assert_not_called()
        self.assertTrue(any("중복 후보가 없습니다" in item.value for item in self.app.info))

    def test_new_scan_and_failed_scan_clear_old_duplicate_results(self):
        result = self.result(("a.txt", 3), ("sub/b.txt", 3))
        self.submit(result)
        with patch("duplicates.find_duplicates", return_value=self.found()):
            self.app.button(key="find_duplicates").click().run()
        self.assertTrue(self.group_tables())
        self.submit(self.result(("unique", 5)))
        self.assertFalse(self.group_tables())
        self.assertNotIn("중복 그룹", self.metrics())
        with patch("scanner.scan", side_effect=ScanError("폴더를 열 수 없습니다.")):
            self.app.button[0].click().run()
        self.assertFalse(self.app.exception)
        self.assertFalse(self.group_tables())

    def test_failed_hash_retry_removes_previous_groups(self):
        self.submit(self.result(("a.txt", 3), ("sub/b.txt", 3)))
        with patch("duplicates.find_duplicates", return_value=self.found()):
            self.app.button(key="find_duplicates").click().run()
        with patch("duplicates.find_duplicates", side_effect=DuplicateError("후보 파일을 읽지 못했습니다.")):
            self.app.button(key="find_duplicates").click().run()
        self.assertFalse(self.app.exception)
        self.assertFalse(self.group_tables())
        self.assertNotIn("중복 그룹", self.metrics())
        self.assertTrue(any("후보 파일을 읽지 못했습니다" in item.value for item in self.app.error))

    def test_partial_result_lists_skipped_files_and_empty_result_has_guidance(self):
        self.submit(self.result(("a.txt", 3), ("sub/b.txt", 3), ("changed.txt", 3)))
        partial = DuplicateResult(self.found().groups, 3, 2, ("changed.txt",), True)
        with patch("duplicates.find_duplicates", return_value=partial):
            self.app.button(key="find_duplicates").click().run()
        self.assertFalse(self.app.exception)
        self.assertTrue(any("일부 파일만 확인" in item.value for item in self.app.warning))
        self.assertTrue(any("changed.txt" in table.value["파일"].tolist() for table in self.app.dataframe if "파일" in table.value))
        with patch("duplicates.find_duplicates", return_value=DuplicateResult((), 3, 3, (), False)):
            self.app.button(key="find_duplicates").click().run()
        self.assertFalse(self.app.warning)
        self.assertFalse(self.group_tables())
        self.assertEqual(self.metrics()["중복 그룹"], "0개")
        self.assertTrue(any("중복 그룹을 찾지 못했습니다" in item.value for item in self.app.info))

    @unittest.skipUnless(shutil.which("rclone"), "Rclone is not installed")
    def test_real_files_show_content_groups_without_changing_files(self):
        contents = {
            "original.txt": b"same!", "sub/copy.txt": b"same!",
            "different.txt": b"other", "unique.txt": b"x",
            "empty-a": b"", "sub/empty-b": b"",
        }
        for name, data in contents.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.app.text_input[0].set_value(str(self.root))
        self.app.button[0].click().run()
        self.app.button(key="find_duplicates").click().run()
        self.assertFalse(self.app.exception)
        self.assertFalse(self.app.error)
        self.assertEqual(self.metrics()["해시 확인 파일"], "5개")
        self.assertEqual(self.metrics()["중복 그룹"], "2개")
        self.assertEqual(self.metrics()["중복 파일"], "4개")
        table = self.group_tables()[0]
        groups = {frozenset(rows["파일"]) for _, rows in table.groupby("그룹")}
        self.assertEqual(groups, {frozenset(("original.txt", "sub/copy.txt")), frozenset(("empty-a", "sub/empty-b"))})
        for name, data in contents.items():
            self.assertEqual((self.root / name).read_bytes(), data)

    @unittest.skipUnless(shutil.which("rclone"), "Rclone is not installed")
    def test_trash_requires_a_keeper_and_fresh_confirmation(self):
        for name in ("keep.txt", "copy.txt"):
            (self.root / name).write_bytes(b"same")
        self.app.text_input[0].set_value(str(self.root))
        self.app.button[0].click().run()
        self.app.button(key="find_duplicates").click().run()
        self.app.multiselect[0].set_value(["keep.txt", "copy.txt"]).run()
        self.assertTrue(next(b for b in self.app.button if b.label == "이동할 파일 확인").disabled)

        self.app.multiselect[0].set_value(["copy.txt"]).run()
        next(b for b in self.app.button if b.label == "이동할 파일 확인").click().run()
        self.app.multiselect[0].set_value(["keep.txt"]).run()
        self.assertFalse(any(b.label == "확인하고 휴지통으로 이동" for b in self.app.button))

        self.app.multiselect[0].set_value(["copy.txt"]).run()
        with patch("duplicates.send2trash") as trash:
            next(b for b in self.app.button if b.label == "이동할 파일 확인").click().run()
            trash.assert_not_called()
            next(b for b in self.app.button if b.label == "확인하고 휴지통으로 이동").click().run()
        trash.assert_called_once_with(str(self.root / "copy.txt"))
        self.assertFalse(self.app.exception)
        self.assertTrue(self.app.success)

    @unittest.skipUnless(shutil.which("rclone"), "Rclone is not installed")
    def test_trash_blocks_when_the_file_to_keep_changes(self):
        for name in ("keep.txt", "copy.txt"):
            (self.root / name).write_bytes(b"same")
        self.app.text_input[0].set_value(str(self.root))
        self.app.button[0].click().run()
        self.app.button(key="find_duplicates").click().run()
        self.app.multiselect[0].set_value(["copy.txt"]).run()
        next(b for b in self.app.button if b.label == "이동할 파일 확인").click().run()
        (self.root / "keep.txt").write_bytes(b"changed")
        with patch("duplicates.send2trash") as trash:
            next(b for b in self.app.button if b.label == "확인하고 휴지통으로 이동").click().run()
        trash.assert_not_called()
        self.assertFalse(self.app.exception)
        self.assertTrue(any("파일이 바뀌었거나 사라졌습니다" in item.value for item in self.app.error))


if __name__ == "__main__":
    unittest.main()
