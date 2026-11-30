from __future__ import annotations

import filecmp
import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class File_entry:
    relpath: str
    size: int


class Backend(Protocol):
    def exists(self, path: Path) -> bool: ...
    def make_dir(self, path: Path) -> None: ...
    def copy_tree(self, src: Path, dst: Path) -> None: ...
    def list_tree(self, path: Path) -> list[File_entry]: ...
    def remove_tree(self, path: Path) -> None: ...
    def copy_file(self, src: Path, dst: Path) -> None: ...
    def remove_file(self, path: Path) -> None: ...
    # Return relpaths of files in `src` that are missing or differ in `dst`.
    def check_tree(self, src: Path, dst: Path) -> list[str]: ...
    def check_files(self, src_dir: Path, dst_dir: Path, filenames: list[str]) -> list[str]: ...


class Local_backend(Backend):
    def exists(self, path: Path | str) -> bool:
        return Path(path).exists()

    def make_dir(self, path: Path | str) -> None:
        Path(path).mkdir(parents=True, exist_ok=True)

    def copy_tree(self, src: Path | str, dst: Path | str) -> None:
        shutil.copytree(Path(src), Path(dst))

    def list_tree(self, path: Path | str) -> list[File_entry]:
        root = Path(path)
        if not root.exists():
            raise FileNotFoundError(root)

        entries = []
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            relpath = str(p.relative_to(root))
            entries.append(File_entry(relpath=relpath, size=p.stat().st_size))

        return sorted(entries, key=lambda e: e.relpath)

    def remove_tree(self, path: Path | str) -> None:
        root = Path(path)

        if not root.exists():
            raise FileNotFoundError(root)

        shutil.rmtree(root)

    def copy_file(self, src: Path | str, dst: Path | str) -> None:
        dst = Path(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(src), dst)

    def remove_file(self, path: Path | str) -> None:
        file = Path(path)

        if not file.exists():
            raise FileNotFoundError(file)

        file.unlink()

    def check_tree(self, src: Path | str, dst: Path | str) -> list[str]:
        relpaths = [e.relpath for e in self.list_tree(src)]
        return self.check_files(src, dst, relpaths)

    def check_files(self, src_dir: Path | str, dst_dir: Path | str, filenames: list[str]) -> list[str]:
        problems = []
        for filename in filenames:
            f1 = Path(src_dir) / filename
            f2 = Path(dst_dir) / filename
            if not f2.is_file() or not filecmp.cmp(f1, f2, shallow=False):
                problems.append(filename)
        return problems


class Rclone_backend(Backend):
    # Parallel transfers: the default (4) leaves LUMI-O bandwidth mostly idle.
    copy_flags = ['--checksum', '--transfers', '32', '--checkers', '32', '--s3-no-check-bucket']

    def exists(self, path: str) -> bool:
        result = subprocess.run(
            ['rclone', 'lsf', str(path)],
            capture_output=True, text=True)
        return result.returncode == 0 and result.stdout.strip() != ''

    def make_dir(self, path: str) -> None:
        subprocess.run(['rclone', 'mkdir', str(path)], check=True)

    def copy_tree(self, src: str, dst: str) -> None:
        subprocess.run(['rclone', 'copy', *self.copy_flags, str(src), str(dst)], check=True)

    def list_tree(self, path: str) -> list[File_entry]:
        result = subprocess.run(
            ['rclone', 'lsjson', '--recursive', '--files-only', str(path)],
            capture_output=True, text=True, check=True)

        entries = [
            File_entry(relpath=e['Path'], size=e['Size'])
            for e in json.loads(result.stdout)
        ]

        return sorted(entries, key=lambda e: e.relpath)

    def remove_tree(self, path: str) -> None:
        subprocess.run(['rclone', 'purge', str(path)], check=True)

    def copy_file(self, src: str, dst: str) -> None:
        subprocess.run(['rclone', 'copyto', *self.copy_flags, str(src), str(dst)], check=True)

    def remove_file(self, path: str) -> None:
        subprocess.run(['rclone', 'deletefile', str(path)], check=True)

    def _check(self, src: str, dst: str, extra_flags: list[str]) -> list[str]:
        """
        Hash-compare `src` against `dst` with `rclone check`, without downloading.
        Fails hard if rclone could not compare hashes, rather than silently passing.
        """
        result = subprocess.run(
            ['rclone', 'check', '--one-way', '--checkers', '32', '--combined', '-', *extra_flags, str(src), str(dst)],
            capture_output=True, text=True)

        # Combined output: '= ' match, '- ' missing in dst, '+ ' missing in src, '* ' differ, '! ' error.
        problems = [line[2:] for line in result.stdout.splitlines() if line[:2] in ('- ', '* ', '! ')]

        if 'could not be checked' in result.stderr:
            raise RuntimeError(f'rclone check could not compare hashes for {src} -> {dst}:\n{result.stderr}')
        if result.returncode != 0 and not problems:
            raise RuntimeError(f'rclone check failed for {src} -> {dst}:\n{result.stderr}')

        return problems

    def check_tree(self, src: str, dst: str) -> list[str]:
        return self._check(src, dst, [])

    def check_files(self, src_dir: str, dst_dir: str, filenames: list[str]) -> list[str]:
        with tempfile.NamedTemporaryFile('w', suffix='.txt') as f:
            f.write('\n'.join(filenames) + '\n')
            f.flush()
            return self._check(src_dir, dst_dir, ['--files-from-raw', f.name])
