# Copyright 2026 - The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Uploads Breakpad symbol files to one or more crash symbol servers.

Inputs can be symbol zips (as made by breakpad_symbols_pkg), directories that
contain .sym files, or single .sym files. The tool runs sym_upload for each
file and server, retrying failed runs. A file that the server already has
counts as uploaded.

Example:

    bazel run @breakpad//symbol_tools:upload_symbols -- \\
        --server=https://prod-crashsymbolcollector-pa.googleapis.com \\
        bazel-bin/path/to/symbols.zip

The API key comes from --key-file, or else from the environment variable named
by --key-env. The tool does not accept the key as an argument and never logs
it; it passes the key only to sym_upload.
"""
from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

DEFAULT_KEY_ENV = "BREAKPAD_SYMBOL_SERVER_KEY"
DEFAULT_JOBS = 16
SYMBOL_SUFFIX = ".sym"
ZIP_SUFFIX = ".zip"
# sym_upload exits with 2 when the server already has the symbol file.
ALREADY_PRESENT_EXIT_CODE = 2
# Written by //symbol_tools:sym_upload_location, relative to this repository.
SYM_UPLOAD_LOCATION = "symbol_tools/sym_upload_location.rlocation"
REDACTED = "******"
# Pauses in seconds before each retry of a failed sym_upload run (3 attempts total).
RETRY_DELAYS_SECONDS: tuple[float, ...] = (5, 30)

logger = logging.getLogger(__name__)

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]
Sleeper = Callable[[float], None]


class UploadError(Exception):
    """An error that stops the upload. The message tells the user what to do."""


@dataclasses.dataclass(frozen=True)
class UploadResult:
    """The outcome of one sym_upload run."""

    symbol_file: Path
    server: str
    returncode: int
    output: str

    @property
    def ok(self) -> bool:
        return self.returncode in (0, ALREADY_PRESENT_EXIT_CODE)

    @property
    def already_present(self) -> bool:
        return self.returncode == ALREADY_PRESENT_EXIT_CODE


def _safe_member_path(name: str) -> PurePosixPath | None:
    """Returns the archive member path, or None if it would leave the target directory."""
    path = PurePosixPath(name.replace("\\", "/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in path.parts[0]:
        return None
    return path


def _extract_symbols(archive_path: Path, destination: Path) -> list[Path]:
    """Extracts the .sym members of a zip into destination and returns their paths."""
    try:
        archive = zipfile.ZipFile(archive_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise UploadError(
            f"Cannot read the symbol archive {archive_path}: {exc}. Rebuild the "
            "archive, or pass the directory with the .sym files instead."
        ) from exc

    extracted = []
    with archive:
        for info in archive.infolist():
            if info.is_dir() or not info.filename.lower().endswith(SYMBOL_SUFFIX):
                continue
            member = _safe_member_path(info.filename)
            if member is None:
                raise UploadError(
                    f"Refusing to extract {info.filename!r} from {archive_path}: the "
                    "path points outside the archive. Recreate the archive with "
                    "breakpad_symbols_pkg."
                )
            target = destination.joinpath(*member.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as sink:
                shutil.copyfileobj(source, sink)
            extracted.append(target)
    return extracted


def collect_symbol_files(inputs: Iterable[Path], staging_dir: Path) -> list[Path]:
    """Returns the .sym files named by inputs, extracting zips into staging_dir."""
    files: list[Path] = []
    for index, item in enumerate(inputs):
        suffix = item.suffix.lower()
        if item.is_dir():
            files.extend(
                sorted(p for p in item.rglob("*") if p.is_file() and p.suffix.lower() == SYMBOL_SUFFIX)
            )
        elif item.is_file() and suffix == ZIP_SUFFIX:
            files.extend(_extract_symbols(item, staging_dir / str(index)))
        elif item.is_file() and suffix == SYMBOL_SUFFIX:
            files.append(item)
        elif not item.exists():
            raise UploadError(
                f"Input {item} does not exist. Pass a symbol .zip, a directory with "
                ".sym files, or a .sym file."
            )
        else:
            raise UploadError(
                f"Input {item} is not a .zip, a directory, or a .sym file. Pass the "
                "symbol archive, not the binary; breakpad_symbols_pkg creates one."
            )
    return files


def read_key(key_file: Path | None, key_env: str, environ: Mapping[str, str]) -> str:
    """Reads the symbol server API key from key_file, or else from environ[key_env]."""
    if key_file is not None:
        try:
            key = key_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise UploadError(
                f"Cannot read the symbol server key from {key_file}: {exc.strerror}. "
                "Check the path and its permissions."
            ) from exc
        if not key:
            raise UploadError(f"The key file {key_file} is empty. Write the symbol server API key into it.")
        return key

    key = environ.get(key_env, "").strip()
    if not key:
        raise UploadError(
            f"No symbol server key. Set the environment variable {key_env}, or pass "
            "--key-file=<path>."
        )
    return key


def find_sym_upload() -> Path:
    """Returns the sym_upload binary that Bazel built together with this tool."""
    from python.runfiles import runfiles  # pylint: disable=import-outside-toplevel

    files = runfiles.Create()
    if files is None:
        raise UploadError(
            "Cannot find the runfiles of upload_symbols. Run it with `bazel run "
            "@breakpad//symbol_tools:upload_symbols`, or pass --sym-upload=<path>."
        )
    repository = files.CurrentRepository() or "_main"
    location_file = files.Rlocation(f"{repository}/{SYM_UPLOAD_LOCATION}")
    if not location_file or not Path(location_file).is_file():
        raise UploadError(
            f"Cannot find {SYM_UPLOAD_LOCATION} in the runfiles of upload_symbols. "
            "Rebuild //symbol_tools:upload_symbols, or pass --sym-upload=<path>."
        )
    rlocation = Path(location_file).read_text(encoding="utf-8").strip()
    sym_upload = files.Rlocation(rlocation)
    if not sym_upload or not Path(sym_upload).is_file():
        raise UploadError(
            f"sym_upload is missing from the runfiles (expected {rlocation}). "
            "Rebuild //symbol_tools:upload_symbols, or pass --sym-upload=<path>."
        )
    return Path(sym_upload)


def sym_upload_command(sym_upload: Path, symbol_file: Path, server: str, key: str, windows: bool) -> list[str]:
    """Returns the sym_upload command line for one file and server."""
    if windows:
        # The Windows symupload takes positional arguments: <file> <url> <key>.
        return [str(sym_upload), "-p", str(symbol_file), server, key]
    return [str(sym_upload), "-p", "sym-upload-v2", "-k", key, str(symbol_file), server]


def redact(text: str, secret: str) -> str:
    """Replaces every occurrence of secret in text."""
    return text.replace(secret, REDACTED) if secret else text


def run_command(command: Sequence[str]) -> subprocess.CompletedProcess:
    """Runs command and captures its output as text."""
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _upload_one(
    runner: Runner,
    command: Sequence[str],
    symbol_file: Path,
    server: str,
    key: str,
    *,
    retry_delays: Sequence[float] = RETRY_DELAYS_SECONDS,
    sleep: Sleeper = time.sleep,
) -> UploadResult:
    total_attempts = len(retry_delays) + 1
    attempt = 1
    while True:
        try:
            process = runner(command)
        except OSError as exc:
            return UploadResult(symbol_file, server, -1, f"cannot start {command[0]}: {exc}")
        output = redact(f"{process.stdout or ''}{process.stderr or ''}", key).strip()
        result = UploadResult(symbol_file, server, process.returncode, output)
        if result.ok or attempt >= total_attempts:
            return result
        delay = retry_delays[attempt - 1]
        logger.warning(
            "Upload of %s to %s failed on attempt %d of %d with exit code %d; retrying in %gs: %s",
            _display_name(symbol_file),
            server,
            attempt,
            total_attempts,
            result.returncode,
            delay,
            result.output or "(no output)",
        )
        sleep(delay)
        attempt += 1


def upload_all(
    files: Sequence[Path],
    servers: Sequence[str],
    key: str,
    sym_upload: Path,
    *,
    windows: bool,
    jobs: int = DEFAULT_JOBS,
    runner: Runner = run_command,
    retry_delays: Sequence[float] = RETRY_DELAYS_SECONDS,
    sleep: Sleeper = time.sleep,
) -> list[UploadResult]:
    """Uploads every file to every server, jobs at a time."""
    tasks = [(symbol_file, server) for server in servers for symbol_file in files]
    if not tasks:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(jobs, len(tasks)))) as pool:
        futures = [
            pool.submit(
                _upload_one,
                runner,
                sym_upload_command(sym_upload, symbol_file, server, key, windows),
                symbol_file,
                server,
                key,
                retry_delays=retry_delays,
                sleep=sleep,
            )
            for symbol_file, server in tasks
        ]
        return [future.result() for future in futures]


def _display_name(symbol_file: Path) -> str:
    # <module>/<debug id>/<module>.sym identifies the file; the staging prefix does not.
    return "/".join(symbol_file.parts[-3:])


def report(results: Sequence[UploadResult], ignore_failures: bool) -> int:
    """Logs the outcome and returns the process exit code."""
    failed = [result for result in results if not result.ok]
    for result in failed:
        logger.error(
            "Upload of %s to %s failed with exit code %d: %s",
            _display_name(result.symbol_file),
            result.server,
            result.returncode,
            result.output or "(no output)",
        )
    logger.info(
        "Uploaded %d of %d symbol files (%d already present, %d failed).",
        len(results) - len(failed),
        len(results),
        sum(1 for result in results if result.already_present),
        len(failed),
    )
    if failed and not ignore_failures:
        logger.error(
            "Some symbol uploads failed. Check the key and the server URL, then run "
            "the upload again; the server skips files it already has."
        )
        return 1
    return 0


def _resolve(path: Path, environ: Mapping[str, str]) -> Path:
    """Resolves a relative path against the directory `bazel run` was started from."""
    if path.is_absolute():
        return path
    base = environ.get("BUILD_WORKING_DIRECTORY")
    return Path(base) / path if base else path


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="upload_symbols",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        metavar="INPUT",
        help="Symbol .zip files, directories that contain .sym files, or .sym files.",
    )
    parser.add_argument(
        "--server",
        dest="servers",
        action="append",
        required=True,
        metavar="URL",
        help="Symbol server URL. Repeat the flag to upload to more than one server.",
    )
    parser.add_argument(
        "--key-env",
        default=DEFAULT_KEY_ENV,
        metavar="NAME",
        help="Environment variable that holds the API key (default: %(default)s).",
    )
    parser.add_argument(
        "--key-file",
        type=Path,
        metavar="PATH",
        help="File that holds the API key. Takes precedence over --key-env.",
    )
    parser.add_argument(
        "--sym-upload",
        type=Path,
        metavar="PATH",
        help="sym_upload binary to use (default: the one built with this tool).",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=DEFAULT_JOBS,
        help="Number of uploads to run at the same time (default: %(default)s).",
    )
    parser.add_argument(
        "--ignore-failures",
        action="store_true",
        help="Exit with 0 even if some uploads fail. Failures are still logged.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log every upload.")
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    runner: Runner = run_command,
    windows: bool | None = None,
    sleep: Sleeper = time.sleep,
) -> int:
    environ = os.environ if environ is None else environ
    windows = os.name == "nt" if windows is None else windows
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    inputs = [_resolve(path, environ) for path in args.inputs]
    try:
        with tempfile.TemporaryDirectory(prefix="upload_symbols_") as staging_dir:
            files = collect_symbol_files(inputs, Path(staging_dir))
            if not files:
                logger.warning(
                    "No .sym files found in %s; nothing to upload.",
                    ", ".join(str(path) for path in inputs),
                )
                return 0
            key = read_key(_resolve(args.key_file, environ) if args.key_file else None, args.key_env, environ)
            sym_upload = _resolve(args.sym_upload, environ) if args.sym_upload else find_sym_upload()
            logger.info(
                "Uploading %d symbol files to %s.",
                len(files),
                ", ".join(args.servers),
            )
            results = upload_all(
                files,
                args.servers,
                key,
                sym_upload,
                windows=windows,
                jobs=args.jobs,
                runner=runner,
                sleep=sleep,
            )
            for result in results:
                logger.debug(
                    "%s -> %s: exit code %d",
                    _display_name(result.symbol_file),
                    result.server,
                    result.returncode,
                )
    except UploadError as exc:
        logger.error("%s", exc)
        return 1
    return report(results, args.ignore_failures)


if __name__ == "__main__":
    sys.exit(main())
