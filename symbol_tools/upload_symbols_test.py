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
import subprocess
import tempfile
import threading
import unittest
import zipfile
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
    """Records sym_upload commands and returns a scripted exit code per file name."""

    def __init__(self, exit_codes=None, output=""):
        self.commands = []
        self.exit_codes = exit_codes or {}
        self.output = output
        self._lock = threading.Lock()

    def __call__(self, command):
        with self._lock:
            self.commands.append(list(command))
        symbol_file = next((arg for arg in command if arg.endswith(".sym")), "")
        code = self.exit_codes.get(Path(symbol_file).name, 0)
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

    def run_main(self, *args, runner, environ=None):
        return upload_symbols.main(
            ["--sym-upload", "/bin/sym_upload", *args],
            environ=self.environ if environ is None else environ,
            runner=runner,
            windows=False,
        )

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

        self.assertEqual(self.run_main("--server", PROD, str(self.symbols), runner=runner), 0)

    def test_failure_returns_1_and_redacts_key(self):
        runner = FakeRunner(exit_codes={"b.sym": 1}, output=f"HTTP 403 for key {KEY}")

        with self.assertLogs(level="ERROR") as logs:
            code = self.run_main("--server", PROD, str(self.symbols), runner=runner)

        self.assertEqual(code, 1)
        text = "\n".join(logs.output)
        self.assertIn("b.sym", text)
        self.assertIn(upload_symbols.REDACTED, text)
        self.assertNotIn(KEY, text)

    def test_ignore_failures_returns_0(self):
        runner = FakeRunner(exit_codes={"b.sym": 1})

        code = self.run_main("--server", PROD, "--ignore-failures", str(self.symbols), runner=runner)

        self.assertEqual(code, 0)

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
        def runner(command):
            raise FileNotFoundError(2, "No such file or directory", command[0])

        self.assertEqual(self.run_main("--server", PROD, str(self.symbols), runner=runner), 1)


class FindSymUploadTest(unittest.TestCase):
    def test_finds_sym_upload_in_runfiles(self):
        sym_upload = upload_symbols.find_sym_upload()

        self.assertTrue(sym_upload.is_file(), sym_upload)
        self.assertIn("sym_upload", sym_upload.name)


if __name__ == "__main__":
    unittest.main()
