# Breakpad symbol tools

Bazel rules and tools that package Breakpad symbol files and upload them to a
crash symbol server. They are product-neutral: the Android Emulator and apksim
both use them.

## Package symbols

```python
load("@breakpad//:breakpad_symbols.bzl", "breakpad_symbols_pkg")

breakpad_symbols_pkg(
    name = "my_symbols",
    binaries = [":my_binary", ":my_shared_library"],
    package_file_name = "my-product-{platform}-symbols.zip",
    package_variables = ":my_version_info",  # Optional PackageVariablesInfo.
)
```

The rule runs `dump_syms` on each binary and writes a zip with the layout that
symbol servers and `minidump_stackwalk` expect:

```
<module_name>/<debug_id>/<module_name>.sym
```

Build the binaries with debug information (in the AEMU toolchain:
`--config=release --config=debug_symbols`). Windows symbols need a Windows
build host, because `dump_syms` reads PDB files through the DIA SDK.

## Upload symbols

```shell
export BREAKPAD_SYMBOL_SERVER_KEY=...   # Or pass --key-file=<path>.
bazel run @breakpad//symbol_tools:upload_symbols -- \
    --server=https://prod-crashsymbolcollector-pa.googleapis.com \
    bazel-bin/path/to/my-product-linux-symbols.zip
```

- Inputs can be symbol zips, directories with `.sym` files, or `.sym` files.
  Relative paths resolve against the directory you ran `bazel run` from.
- Repeat `--server` to upload to more than one server.
- The key is read from `--key-file` or from the variable named by `--key-env`
  (default `BREAKPAD_SYMBOL_SERVER_KEY`). It is never logged.
- Files the server already has count as uploaded, so a rerun is safe.
- Failed `sym_upload` runs are retried twice (after 5 s and 30 s, 3 attempts
  total), logging a warning with the redacted output before each retry.
- The tool exits with 1 if any upload fails. `--ignore-failures` logs the
  failures and exits with 0.

When cross-compiling, build the tool for the host platform: it runs
`sym_upload` on the machine that does the upload.
