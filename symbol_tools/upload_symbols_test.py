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
import logging
import subprocess
import tempfile
import threading
import unittest
import zipfile
from collections import Counter
from pathlib import Path

from symbol_tools import upload_symbols

KEY = "secret-key-123"
PROD = "https://prod.example.com"
STAGING = "https://staging.example.com"
# Non-ASCII directory name, to cover Unicode paths on every host.
UNICODE_DIR = "测试_🚀_é"


def write_sym(path: Path, module: str = "libfoo.so", debug_id: str = "ABCDEF0123456789ABCDEF01234567890") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"MODULE Linux x86_64 {debug_id} {module}\nPUBLIC 0 0 f\n", encoding="utf-8", newline="\n")
    return path


class FakeRunner:
    """Records sym_upload commands and returns scripted exit codes per file name."""

    def __init__(self, exit_codes=None, output=""):
        self.commands = []
        self.exit_codes = exit_codes or {}
        self.output = output
        self._call_counts = {}
        self._lock = threading.Lock()

    def __call__(self, command):
        symbol_file = next((arg for arg in command if arg.endswith(".sym")), "")
        name = Path(symbol_file).name
        with self._lock:
            self.commands.append(list(command))
            call_index = self._call_counts.get(name, 0)
            self._call_counts[name] = call_index + 1
        scripted = self.exit_codes.get(name, 0)
        if isinstance(scripted, int):
            code = scripted
        else:
            code = scripted[min(call_index, len(scripted) - 1)]
        return subprocess.CompletedProcess(command, code, stdout="", stderr=self.output)


class CollectSymbolFilesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.staging = self.tmp / "staging"

    def tearDown(self):
        self._tmp.cleanup()

    def test_directory_with_unicode_name_finds_sym_files_only(self):
        root = self.tmp / UNICODE_DIR
        a = write_sym(root / "a" / "a.sym")
        b = write_sym(root / "b.SYM")
        (root / "notes.txt").write_text("x", encoding="utf-8")

        files = upload_symbols.collect_symbol_files([root], self.staging)

        self.assertEqual(sorted(files), sorted([a, b]))

    def test_zip_extracts_sym_members_with_layout(self):
        archive = self.tmp / "symbols.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("libfoo.so/ID/libfoo.so.sym", "MODULE Linux x86_64 ID libfoo.so\n")
            zf.writestr("README", "not a symbol")

        files = upload_symbols.collect_symbol_files([archive], self.staging)

        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parts[-3:], ("libfoo.so", "ID", "libfoo.so.sym"))
        self.assertTrue(files[0].is_relative_to(self.staging))
        self.assertEqual(files[0].read_text(encoding="utf-8"), "MODULE Linux x86_64 ID libfoo.so\n")

    def test_single_sym_file(self):
        sym = write_sym(self.tmp / "x.sym")
        self.assertEqual(upload_symbols.collect_symbol_files([sym], self.staging), [sym])

    def test_zip_member_outside_archive_is_rejected(self):
        archive = self.tmp / "evil.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("../evil.sym", "MODULE")

        with self.assertRaisesRegex(upload_symbols.UploadError, "outside the archive"):
            upload_symbols.collect_symbol_files([archive], self.staging)

    def test_corrupt_zip_is_reported(self):
        archive = self.tmp / "broken.zip"
        archive.write_bytes(b"not a zip")

        with self.assertRaisesRegex(upload_symbols.UploadError, "Cannot read the symbol archive"):
            upload_symbols.collect_symbol_files([archive], self.staging)

    def test_missing_input_is_reported(self):
        with self.assertRaisesRegex(upload_symbols.UploadError, "does not exist"):
            upload_symbols.collect_symbol_files([self.tmp / "missing.zip"], self.staging)

    def test_binary_input_is_rejected(self):
        binary = self.tmp / "libfoo.so"
        binary.write_bytes(b"\x7fELF")

        with self.assertRaisesRegex(upload_symbols.UploadError, "not a .zip"):
            upload_symbols.collect_symbol_files([binary], self.staging)


class ReadKeyTest(unittest.TestCase):
    def test_key_from_environment(self):
        self.assertEqual(upload_symbols.read_key(None, "MY_KEY", {"MY_KEY": f" {KEY}\n"}), KEY)

    def test_key_file_takes_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / UNICODE_DIR / "key"
            key_file.parent.mkdir()
            key_file.write_text(f"{KEY}\n", encoding="utf-8")

            self.assertEqual(upload_symbols.read_key(key_file, "MY_KEY", {"MY_KEY": "other"}), KEY)

    def test_missing_key_names_the_variable(self):
        with self.assertRaisesRegex(upload_symbols.UploadError, "MY_KEY"):
            upload_symbols.read_key(None, "MY_KEY", {})

    def test_empty_key_file_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "key"
            key_file.write_text("\n", encoding="utf-8")

            with self.assertRaisesRegex(upload_symbols.UploadError, "is empty"):
                upload_symbols.read_key(key_file, "MY_KEY", {})

    def test_unreadable_key_file_is_reported(self):
        with self.assertRaisesRegex(upload_symbols.UploadError, "Cannot read the symbol server key"):
            upload_symbols.read_key(Path("/nonexistent/key"), "MY_KEY", {})


class SymUploadCommandTest(unittest.TestCase):
    def test_posix_command_uses_v2_protocol(self):
        command = upload_symbols.sym_upload_command(Path("sym_upload"), Path("a.sym"), PROD, KEY, windows=False)
        self.assertEqual(command, ["sym_upload", "-p", "sym-upload-v2", "-k", KEY, "a.sym", PROD])

    def test_windows_command_uses_positional_key(self):
        command = upload_symbols.sym_upload_command(Path("symupload.exe"), Path("a.sym"), PROD, KEY, windows=True)
        self.assertEqual(command, ["symupload.exe", "-p", "a.sym", PROD, KEY])


class MainTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.symbols = self.tmp / UNICODE_DIR
        write_sym(self.symbols / "a.sym")
        write_sym(self.symbols / "b.sym", module="libbar.so")
        self.environ = {"BREAKPAD_SYMBOL_SERVER_KEY": KEY}

    def tearDown(self):
        self._tmp.cleanup()

    def run_main(self, *args, runner, environ=None, sleeps=None):
        sleep_lock = threading.Lock()
        recorded = [] if sleeps is None else sleeps

        def fake_sleep(seconds):
            with sleep_lock:
                recorded.append(seconds)

        return upload_symbols.main(
            ["--sym-upload", "/bin/sym_upload", *args],
            environ=self.environ if environ is None else environ,
            runner=runner,
            windows=False,
            sleep=fake_sleep,
        )

    @staticmethod
    def call_counts(runner):
        return Counter(Path(command[5]).name for command in runner.commands)

    def test_uploads_every_file_to_every_server(self):
        runner = FakeRunner()

        code = self.run_main("--server", PROD, "--server", STAGING, str(self.symbols), runner=runner)

        self.assertEqual(code, 0)
        uploads = sorted((Path(c[5]).name, c[6]) for c in runner.commands)
        self.assertEqual(
            uploads,
            [("a.sym", PROD), ("a.sym", STAGING), ("b.sym", PROD), ("b.sym", STAGING)],
        )

    def test_already_present_counts_as_success(self):
        runner = FakeRunner(exit_codes={"a.sym": upload_symbols.ALREADY_PRESENT_EXIT_CODE})
        sleeps = []

        with self.assertLogs(upload_symbols.logger, level="INFO") as logs:
            code = self.run_main("--server", PROD, str(self.symbols), runner=runner, sleeps=sleeps)

        self.assertEqual(code, 0)
        self.assertEqual(self.call_counts(runner), {"a.sym": 1, "b.sym": 1})
        self.assertEqual(sleeps, [])
        self.assertEqual([r for r in logs.records if r.levelno >= logging.WARNING], [])

    def test_retries_failed_upload_and_succeeds(self):
        runner = FakeRunner(
            exit_codes={"b.sym": [1, 0]},
            output="Failed to send symbol file: Response code 504",
        )
        sleeps = []

        with self.assertLogs(upload_symbols.logger, level="WARNING") as logs:
            code = self.run_main("--server", PROD, str(self.symbols), runner=runner, sleeps=sleeps)

        self.assertEqual(code, 0)
        self.assertEqual(self.call_counts(runner), {"a.sym": 1, "b.sym": 2})
        self.assertEqual(sleeps, [upload_symbols.RETRY_DELAYS_SECONDS[0]])
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        errors = [r.getMessage() for r in logs.records if r.levelno >= logging.ERROR]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(errors, [])
        self.assertIn("b.sym", warnings[0])
        self.assertIn(PROD, warnings[0])
        self.assertIn("exit code 1", warnings[0])
        self.assertIn("attempt 1 of 3", warnings[0])
        self.assertIn("Response code 504", warnings[0])

    def test_retries_until_final_attempt_and_accepts_already_present(self):
        runner = FakeRunner(
            exit_codes={"b.sym": [1, 1, upload_symbols.ALREADY_PRESENT_EXIT_CODE]},
            output="Failed to send symbol file: Response code 502",
        )
        sleeps = []

        with self.assertLogs(upload_symbols.logger, level="WARNING") as logs:
            code = self.run_main("--server", PROD, str(self.symbols), runner=runner, sleeps=sleeps)

        self.assertEqual(code, 0)
        self.assertEqual(self.call_counts(runner), {"a.sym": 1, "b.sym": 3})
        self.assertEqual(sleeps, list(upload_symbols.RETRY_DELAYS_SECONDS))
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        errors = [r.getMessage() for r in logs.records if r.levelno >= logging.ERROR]
        self.assertEqual(len(warnings), 2)
        self.assertEqual(errors, [])
        self.assertIn("attempt 1 of 3", warnings[0])
        self.assertIn("attempt 2 of 3", warnings[1])

    def test_retry_warning_redacts_key_and_omits_command(self):
        runner = FakeRunner(
            exit_codes={"b.sym": [1, 0]},
            output=f"Response code 503 for key {KEY}",
        )
        sleeps = []

        with self.assertLogs(upload_symbols.logger, level="WARNING") as logs:
            code = self.run_main("--server", PROD, str(self.symbols), runner=runner, sleeps=sleeps)

        self.assertEqual(code, 0)
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Response code 503", warnings[0])
        self.assertIn(upload_symbols.REDACTED, warnings[0])
        self.assertNotIn(KEY, warnings[0])
        self.assertNotIn("/bin/sym_upload", warnings[0])
        self.assertNotIn("sym-upload-v2", warnings[0])

    def test_failure_returns_1_and_redacts_key(self):
        runner = FakeRunner(exit_codes={"b.sym": 1}, output=f"HTTP 403 for key {KEY}")
        sleeps = []

        with self.assertLogs(upload_symbols.logger, level="WARNING") as logs:
            code = self.run_main("--server", PROD, str(self.symbols), runner=runner, sleeps=sleeps)

        self.assertEqual(code, 1)
        expected_attempts = len(upload_symbols.RETRY_DELAYS_SECONDS) + 1
        self.assertEqual(self.call_counts(runner), {"a.sym": 1, "b.sym": expected_attempts})
        self.assertEqual(sleeps, list(upload_symbols.RETRY_DELAYS_SECONDS))
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        errors = [r.getMessage() for r in logs.records if r.levelno == logging.ERROR]
        self.assertEqual(len(warnings), len(upload_symbols.RETRY_DELAYS_SECONDS))
        self.assertTrue(errors)
        error_text = "\n".join(errors)
        self.assertIn("b.sym", error_text)
        self.assertIn(upload_symbols.REDACTED, error_text)
        self.assertNotIn(KEY, "\n".join(logs.output))

    def test_ignore_failures_returns_0(self):
        runner = FakeRunner(exit_codes={"b.sym": 1})
        sleeps = []

        code = self.run_main("--server", PROD, "--ignore-failures", str(self.symbols), runner=runner, sleeps=sleeps)

        self.assertEqual(code, 0)
        expected_attempts = len(upload_symbols.RETRY_DELAYS_SECONDS) + 1
        self.assertEqual(self.call_counts(runner), {"a.sym": 1, "b.sym": expected_attempts})
        self.assertEqual(sleeps, list(upload_symbols.RETRY_DELAYS_SECONDS))

    def test_missing_key_fails_before_uploading(self):
        runner = FakeRunner()

        self.assertEqual(self.run_main("--server", PROD, str(self.symbols), runner=runner, environ={}), 1)
        self.assertEqual(runner.commands, [])

    def test_no_symbol_files_is_not_an_error(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        runner = FakeRunner()

        self.assertEqual(self.run_main("--server", PROD, str(empty), runner=runner, environ={}), 0)
        self.assertEqual(runner.commands, [])

    def test_relative_inputs_resolve_against_bazel_working_directory(self):
        runner = FakeRunner()
        environ = dict(self.environ, BUILD_WORKING_DIRECTORY=str(self.tmp))

        code = self.run_main("--server", PROD, UNICODE_DIR, runner=runner, environ=environ)

        self.assertEqual(code, 0)
        self.assertEqual(len(runner.commands), 2)

    def test_unstartable_sym_upload_is_a_failure(self):
        calls = []
        lock = threading.Lock()
        sleeps = []

        def runner(command):
            with lock:
                calls.append(list(command))
            raise FileNotFoundError(2, "No such file or directory", command[0])

        with self.assertLogs(upload_symbols.logger, level="WARNING") as logs:
            code = self.run_main("--server", PROD, str(self.symbols), runner=runner, sleeps=sleeps)

        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [])
        self.assertEqual([r for r in logs.records if r.levelno == logging.WARNING], [])


class FindSymUploadTest(unittest.TestCase):
    def test_finds_sym_upload_in_runfiles(self):
        sym_upload = upload_symbols.find_sym_upload()

        self.assertTrue(sym_upload.is_file(), sym_upload)
        self.assertIn("sym_upload", sym_upload.name)


if __name__ == "__main__":
    unittest.main()
