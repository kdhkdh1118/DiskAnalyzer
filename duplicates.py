"""Find duplicate files by hashing only files that share a scanned size."""

import json
import os
import stat
import subprocess
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from send2trash import send2trash

from scanner import FileEntry, ScanResult


class DuplicateError(Exception):
    """The candidate files could not be checked."""


@dataclass(frozen=True)
class DuplicateGroup:
    size: int
    digest: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class DuplicateResult:
    groups: tuple[DuplicateGroup, ...]
    candidate_count: int
    hashed_count: int
    skipped_paths: tuple[str, ...]
    is_partial: bool
    file_states: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)


def size_candidates(files: tuple[FileEntry, ...]) -> tuple[FileEntry, ...]:
    counts = Counter(entry.size for entry in files if entry.size >= 0)
    return tuple(entry for entry in files if counts[entry.size] > 1)


def _safe_relative(path: str) -> bool:
    if not path or any(character in path for character in "\r\n\0"):
        return False
    # Rclone의 제어문자/escape 표시는 실제 로컬 파일명과 혼동하지 않는다.
    if any("\u2400" <= character <= "\u2421" or character == "\u201b" for character in path):
        return False
    normalized = path.replace("\\", "/") if os.name == "nt" else path
    return (
        not Path(path).is_absolute()
        and all(part not in ("", ".", "..") for part in normalized.split("/"))
    )


def _file_state(root: Path, relative_path: str) -> tuple[int, int, int, int] | None:
    try:
        target = root.joinpath(*relative_path.split("/"))
        if not target.is_relative_to(root) or target.resolve(strict=True) != target:
            return None
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except (OSError, RuntimeError, ValueError):
        return None


def _digest(item: dict) -> str | None:
    hashes = item.get("Hashes")
    if not isinstance(hashes, dict):
        return None
    for name, value in hashes.items():
        if isinstance(name, str) and name.lower().replace("-", "") == "sha256":
            if (
                isinstance(value, str)
                and len(value) == 64
                and all(character in "0123456789abcdefABCDEF" for character in value)
            ):
                return value.lower()
    return None


def _with_detail(message: str, stderr: str) -> str:
    lines = [line for line in stderr.splitlines() if line.strip()]
    return f"{message}\n\n{lines[-1]}" if lines else message


def find_duplicates(result: ScanResult) -> DuplicateResult:
    if is_onedrive_path(result.root):
        raise DuplicateError("OneDrive 동기화 폴더에서는 중복 파일을 검사하지 않습니다.")
    candidates = size_candidates(result.files)
    if not candidates:
        return DuplicateResult((), 0, 0, (), result.is_partial)

    try:
        if result.root.is_symlink() or result.root.resolve(strict=True) != result.root:
            raise DuplicateError("분석한 폴더 경로가 변경되었습니다. 폴더를 다시 분석해 주세요.")
    except (OSError, RuntimeError, ValueError) as exc:
        raise DuplicateError("분석한 폴더를 열 수 없습니다. 폴더를 다시 분석해 주세요.") from exc

    available = {}
    states = {}
    for entry in candidates:
        if _safe_relative(entry.relative_path) and not is_onedrive_path(
            result.root / entry.relative_path
        ):
            state = _file_state(result.root, entry.relative_path)
            if state is not None and state[2] == entry.size:
                available[entry.relative_path] = entry
                states[entry.relative_path] = state
    if not available:
        raise DuplicateError(
            "검사할 후보 파일을 읽을 수 없습니다. 파일의 변경 여부와 접근 권한을 확인해 주세요."
            " 줄바꿈이나 일부 특수문자가 포함된 파일명은 검사할 수 없습니다."
        )

    try:
        with tempfile.TemporaryDirectory(prefix="disk-analyzer-hashes-") as temporary:
            filter_path = Path(temporary) / "candidates.txt"
            # Windows에서도 필터 파일을 닫은 뒤 Rclone이 읽도록 한다.
            with filter_path.open("w", encoding="utf-8", newline="\n") as output:
                for path in available:
                    output.write(f"{path}\n")
            process = subprocess.run(
                [
                    "rclone", "lsjson", "--hash-type", "SHA-256", "--recursive",
                    "--files-only", "--skip-links", "--files-from-raw", str(filter_path),
                    "--config", "", str(result.root),
                ],
                capture_output=True,
                encoding="utf-8",
                check=False,
            )
    except FileNotFoundError as exc:
        raise DuplicateError("Rclone을 설치하고 PATH에 추가해 주세요.") from exc
    except (OSError, UnicodeError) as exc:
        raise DuplicateError("중복 검사를 준비하거나 Rclone 결과를 읽지 못했습니다.") from exc

    try:
        listing = json.loads(process.stdout)
        if not isinstance(listing, list):
            raise ValueError("Expected a hash list")
    except (ValueError, TypeError) as exc:
        raise DuplicateError(
            _with_detail("후보 파일의 해시 목록을 읽지 못했습니다. 접근 권한을 확인해 주세요.", process.stderr)
        ) from exc

    hashed = {}
    for item in listing:
        if not isinstance(item, dict):
            continue
        path = item.get("Path")
        if not isinstance(path, str) or path not in available:
            continue
        entry = available[path]
        if item.get("Size") != entry.size:
            continue
        if entry.modified_at and item.get("ModTime") != entry.modified_at:
            continue
        if _file_state(result.root, path) != states[path]:
            continue
        digest = _digest(item)
        if digest is not None:
            hashed[path] = digest

    if not hashed:
        raise DuplicateError(
            _with_detail(
                "후보 파일의 해시를 읽지 못했습니다. 파일의 변경 여부와 읽기 권한을 확인해 주세요.",
                process.stderr,
            )
        )
    grouped = defaultdict(list)
    for path, digest in hashed.items():
        grouped[(available[path].size, digest)].append(path)
    groups = tuple(
        DuplicateGroup(size, digest, tuple(sorted(paths)))
        for (size, digest), paths in sorted(
            grouped.items(), key=lambda item: (-item[0][0], item[0][1])
        )
        if len(paths) > 1
    )
    skipped = tuple(entry.relative_path for entry in candidates if entry.relative_path not in hashed)
    return DuplicateResult(
        groups, len(candidates), len(hashed), skipped,
        result.is_partial or bool(skipped) or process.returncode != 0,
        {path: states[path] for group in groups for path in group.paths},
    )


def is_onedrive_path(path: Path) -> bool:
    for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        directory = os.environ.get(name)
        if directory and path.is_relative_to(Path(directory).resolve()):
            return True
    return False


def move_duplicates_to_trash(
    root: Path, result: DuplicateResult, selected: tuple[str, ...]
) -> tuple[int, str | None]:
    """Move confirmed files and report how many moved if a later move fails."""
    paths = set(selected)
    known = {path for group in result.groups for path in group.paths}
    if not paths or len(paths) != len(selected) or not paths <= known:
        raise DuplicateError("중복 목록에서 이동할 파일을 다시 선택해 주세요.")

    groups = [group for group in result.groups if paths.intersection(group.paths)]
    if any(paths.issuperset(group.paths) for group in groups):
        raise DuplicateError("중복 그룹마다 최소 한 개의 파일을 남겨 주세요.")

    def validate(path: str) -> None:
        if not _safe_relative(path) or is_onedrive_path(root / path):
            raise DuplicateError(f"안전하게 이동할 수 없는 경로입니다. ({path})")
        state = result.file_states.get(path)
        if state is None or _file_state(root, path) != state:
            raise DuplicateError(f"파일이 바뀌었거나 사라졌습니다. 다시 분석해 주세요. ({path})")

    # 이동 전에 정리 대상과 남길 파일을 모두 확인한다.
    keepers = {}
    for group in groups:
        retained = tuple(path for path in group.paths if path not in paths)
        for path in group.paths:
            validate(path)
            if path in paths:
                keepers[path] = retained

    moved = 0
    for path in selected:
        try:
            for retained in keepers[path]:
                validate(retained)
            validate(path)
            send2trash(str(root / path))
        except (DuplicateError, OSError) as exc:
            return moved, f"휴지통으로 옮기지 못했습니다. ({path}) {exc}"
        moved += 1
    return moved, None
