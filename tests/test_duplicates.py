import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from duplicates import DuplicateError, find_duplicates, size_candidates
from scanner import FileEntry, ScanResult, scan


class DuplicateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def entry(self, path, size=4, modified_at=""):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * size)
        return FileEntry(path, size, modified_at)

    def result(self, *entries, partial=False):
        return ScanResult(self.root, tuple(entries), partial)

    def item(self, entry, digest="a" * 64, **changes):
        item = {
            "Path": entry.relative_path,
            "Size": entry.size,
            "ModTime": entry.modified_at,
            "Hashes": {"sha256": digest},
        }
        item.update(changes)
        return item

    def process(self, listing, returncode=0, stderr=""):
        return subprocess.CompletedProcess([], returncode, json.dumps(listing), stderr)

    def test_candidates_require_repeated_sizes_and_include_empty_files(self):
        entries = (
            FileEntry("a", 4, ""), FileEntry("unique", 5, ""),
            FileEntry("empty-a", 0, ""), FileEntry("b", 4, ""),
            FileEntry("empty-b", 0, ""),
        )
        self.assertEqual(size_candidates(entries), (entries[0], entries[2], entries[3], entries[4]))

    @patch("duplicates.subprocess.run")
    def test_no_candidates_does_not_invoke_rclone(self, run):
        result = find_duplicates(self.result(self.entry("unique", 1), partial=True))
        run.assert_not_called()
        self.assertEqual(result.candidate_count, 0)
        self.assertEqual(result.hashed_count, 0)
        self.assertEqual(result.groups, ())
        self.assertTrue(result.is_partial)

    @patch("duplicates.subprocess.run")
    def test_filter_contains_only_exact_candidates_and_is_removed(self, run):
        first = self.entry(" #한글.txt")
        second = self.entry("nested/;two.txt ")
        unique = self.entry("unique.txt", 10)
        captured = []

        def hash_files(command, **kwargs):
            manifest = Path(command[command.index("--files-from-raw") + 1])
            captured.append(manifest)
            with manifest.open("r", encoding="utf-8") as stream:
                self.assertEqual(stream.read(), " #한글.txt\nnested/;two.txt \n")
            self.assertEqual(command[command.index("--hash-type") + 1], "SHA-256")
            self.assertIn("--skip-links", command)
            return self.process([self.item(first), self.item(second)])

        run.side_effect = hash_files
        result = find_duplicates(self.result(first, second, unique))
        self.assertEqual(result.candidate_count, 2)
        self.assertEqual(result.hashed_count, 2)
        self.assertEqual(result.groups[0].paths, (first.relative_path, second.relative_path))
        self.assertFalse(result.is_partial)
        self.assertFalse(captured[0].exists())

    @patch("duplicates.subprocess.run")
    def test_grouping_requires_both_equal_hash_and_equal_size(self, run):
        entries = [self.entry("a", 2), self.entry("b", 2), self.entry("c", 3), self.entry("d", 3)]
        run.return_value = self.process([self.item(entry) for entry in entries])
        result = find_duplicates(self.result(*entries))
        self.assertEqual([(group.size, group.paths) for group in result.groups], [(3, ("c", "d")), (2, ("a", "b"))])
        self.assertEqual(result.hashed_count, 4)

    @patch("duplicates.subprocess.run")
    def test_same_size_with_different_hashes_is_not_a_duplicate(self, run):
        first, second = self.entry("a"), self.entry("b")
        run.return_value = self.process([self.item(first), self.item(second, "b" * 64)])
        result = find_duplicates(self.result(first, second))
        self.assertEqual(result.groups, ())
        self.assertEqual(result.hashed_count, 2)
        self.assertFalse(result.is_partial)

    @patch("duplicates.subprocess.run")
    def test_changed_metadata_and_missing_hash_are_skipped(self, run):
        entries = [self.entry(name, modified_at="original") for name in ("a", "b", "c", "d")]
        run.return_value = self.process([
            self.item(entries[0], Hashes={"SHA-256": "A" * 64}),
            self.item(entries[1], ModTime="changed"),
            self.item(entries[2], Size=100),
            self.item(entries[3], Hashes={}),
            {"Path": "unexpected", "Size": 4, "Hashes": {"sha256": "a" * 64}},
        ])
        result = find_duplicates(self.result(*entries))
        self.assertEqual(result.hashed_count, 1)
        self.assertEqual(result.skipped_paths, ("b", "c", "d"))
        self.assertTrue(result.is_partial)

    @patch("duplicates.subprocess.run")
    def test_file_changed_while_hashing_is_skipped(self, run):
        first, second = self.entry("a"), self.entry("b")

        def hash_files(*args, **kwargs):
            target = self.root / "b"
            previous = target.stat()
            target.write_bytes(b"else")
            os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
            return self.process([self.item(first), self.item(second)])

        run.side_effect = hash_files
        result = find_duplicates(self.result(first, second))
        self.assertEqual(result.hashed_count, 1)
        self.assertEqual(result.skipped_paths, ("b",))
        self.assertTrue(result.is_partial)

    @patch("duplicates.subprocess.run")
    def test_partial_process_preserves_valid_hashes(self, run):
        entries = [self.entry(name) for name in ("a", "b", "denied")]
        run.return_value = self.process(
            [self.item(entries[0]), self.item(entries[1])],
            returncode=6, stderr="denied: permission denied",
        )
        result = find_duplicates(self.result(*entries))
        self.assertEqual(result.groups[0].paths, ("a", "b"))
        self.assertEqual(result.skipped_paths, ("denied",))
        self.assertTrue(result.is_partial)

    @patch("duplicates.subprocess.run")
    def test_all_failed_hashes_raise_with_rclone_detail(self, run):
        first, second = self.entry("a"), self.entry("b")
        run.return_value = self.process([], stderr="permission denied", returncode=6)
        with self.assertRaisesRegex(DuplicateError, "permission denied"):
            find_duplicates(self.result(first, second))

    @patch("duplicates.subprocess.run")
    def test_malformed_output_raises_instead_of_reporting_no_duplicates(self, run):
        first, second = self.entry("a"), self.entry("b")
        run.return_value = subprocess.CompletedProcess([], 1, "[", "read failed")
        with self.assertRaisesRegex(DuplicateError, "read failed"):
            find_duplicates(self.result(first, second))

    @patch("duplicates.subprocess.run", side_effect=FileNotFoundError)
    def test_missing_rclone_has_installation_guidance(self, run):
        with self.assertRaisesRegex(DuplicateError, "Rclone을 설치"):
            find_duplicates(self.result(self.entry("a"), self.entry("b")))

    @unittest.skipUnless(os.name == "posix", "Requires POSIX filenames")
    @patch("duplicates.subprocess.run")
    def test_newline_paths_are_never_written_to_raw_filter(self, run):
        entries = [self.entry(name) for name in ("a", "b", "line\nbreak", "carriage\rreturn")]

        def hash_files(command, **kwargs):
            manifest = Path(command[command.index("--files-from-raw") + 1])
            self.assertEqual(manifest.read_text(encoding="utf-8"), "a\nb\n")
            return self.process([self.item(entries[0]), self.item(entries[1])])

        run.side_effect = hash_files
        result = find_duplicates(self.result(*entries))
        self.assertEqual(result.hashed_count, 2)
        self.assertEqual(result.skipped_paths, ("line\nbreak", "carriage\rreturn"))
        self.assertTrue(result.is_partial)


@unittest.skipUnless(shutil.which("rclone"), "Rclone is not installed")
class RcloneDuplicateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def write(self, path, content=b"same"):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def deny(self, path):
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("Permission checks require an unprivileged POSIX user")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)

    def test_real_hashes_duplicate_content_and_empty_files_only(self):
        self.write("a.bin")
        self.write("sub/b.bin")
        self.write("different.bin", b"else")
        self.write("empty-a", b"")
        self.write("empty-b", b"")
        self.write("unique.bin", b"longer")
        scanned = scan(str(self.root))
        result = find_duplicates(scanned)
        self.assertEqual(result.candidate_count, 5)
        self.assertEqual(result.hashed_count, 5)
        self.assertEqual(
            [(group.size, group.digest, group.paths) for group in result.groups],
            [
                (4, hashlib.sha256(b"same").hexdigest(), ("a.bin", "sub/b.bin")),
                (0, hashlib.sha256(b"").hexdigest(), ("empty-a", "empty-b")),
            ],
        )
        self.assertFalse(result.is_partial)
        self.assertEqual((self.root / "a.bin").read_bytes(), b"same")

    def test_real_same_size_file_changed_since_scan_is_skipped(self):
        for name in ("a", "b", "changed"):
            self.write(name)
        scanned = scan(str(self.root))
        target = self.root / "changed"
        previous = target.stat()
        target.write_bytes(b"else")
        os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
        result = find_duplicates(scanned)
        self.assertEqual(result.groups[0].paths, ("a", "b"))
        self.assertEqual(result.hashed_count, 2)
        self.assertEqual(result.skipped_paths, ("changed",))
        self.assertTrue(result.is_partial)

    def test_real_deleted_candidate_is_skipped(self):
        for name in ("a", "b", "deleted"):
            self.write(name)
        scanned = scan(str(self.root))
        (self.root / "deleted").unlink()
        result = find_duplicates(scanned)
        self.assertEqual(result.groups[0].paths, ("a", "b"))
        self.assertEqual(result.skipped_paths, ("deleted",))
        self.assertTrue(result.is_partial)

    def test_real_unreadable_candidate_keeps_other_duplicate_groups(self):
        for name in ("a", "b", "denied"):
            self.write(name)
        scanned = scan(str(self.root))
        self.deny(self.root / "denied")
        result = find_duplicates(scanned)
        self.assertEqual(result.groups[0].paths, ("a", "b"))
        self.assertEqual(result.hashed_count, 2)
        self.assertEqual(result.skipped_paths, ("denied",))
        self.assertTrue(result.is_partial)

    def test_real_all_candidates_unreadable_raises(self):
        self.write("a")
        self.write("b")
        scanned = scan(str(self.root))
        self.deny(self.root / "a")
        self.deny(self.root / "b")
        with self.assertRaisesRegex(DuplicateError, "읽기|해시"):
            find_duplicates(scanned)

    def test_real_unique_unreadable_file_is_not_hashed(self):
        self.write("a")
        self.write("b")
        unique = self.write("unique.bin", b"unique-size")
        scanned = scan(str(self.root))
        self.deny(unique)
        result = find_duplicates(scanned)
        self.assertEqual(result.candidate_count, 2)
        self.assertEqual(result.hashed_count, 2)
        self.assertFalse(result.is_partial)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks")
    def test_replaced_root_symlink_is_rejected_before_hashing(self):
        root = self.root / "scanned"
        root.mkdir()
        (root / "a").write_bytes(b"same")
        (root / "b").write_bytes(b"same")
        scanned = scan(str(root))
        root.rename(self.root / "original")
        external = self.root / "external"
        external.mkdir()
        (external / "a").write_bytes(b"else")
        (external / "b").write_bytes(b"else")
        root.symlink_to(external, target_is_directory=True)
        with patch("duplicates.subprocess.run") as run:
            with self.assertRaisesRegex(DuplicateError, "폴더 경로가 변경"):
                find_duplicates(scanned)
        run.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Requires POSIX filenames")
    def test_real_special_names_and_newline_exclusion(self):
        first = " #한글.txt"
        second = "nested/;two.txt "
        self.write(first)
        self.write(second)
        self.write("line\nbreak.txt")
        self.write("line", b"x")
        self.write("break.txt", b"xx")
        scanned = scan(str(self.root))
        result = find_duplicates(scanned)
        self.assertEqual(result.candidate_count, 3)
        self.assertEqual(result.hashed_count, 2)
        self.assertEqual(result.groups[0].paths, (first, second))
        newline_path = next(
            entry.relative_path for entry in scanned.files
            if entry.relative_path not in (first, second, "line", "break.txt")
        )
        self.assertEqual(result.skipped_paths, (newline_path,))
        self.assertTrue(result.is_partial)

    @unittest.skipUnless(os.name == "posix", "Requires POSIX filenames")
    def test_encoded_control_name_cannot_match_a_different_literal_filename(self):
        self.write("a")
        self.write("b")
        self.write("line\nbreak.txt", b"else")
        self.write("line␊break.txt")
        scanned = scan(str(self.root))
        result = find_duplicates(scanned)
        self.assertEqual(result.candidate_count, 4)
        self.assertEqual(result.hashed_count, 2)
        self.assertEqual(result.groups[0].paths, ("a", "b"))
        self.assertEqual(
            set(result.skipped_paths),
            {entry.relative_path for entry in scanned.files} - {"a", "b"},
        )
        self.assertTrue(result.is_partial)


if __name__ == "__main__":
    unittest.main()
