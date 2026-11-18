"""Bazel rule for extracting breakpad symbols.

The rule extracts symbols from binaries using the `dump_syms` tool.
For each input binary, it generates a `.sym` file.

### Output Location
The generated `.sym` files are located in the Bazel output directory under the
package where the rule is instantiated. To avoid filename collisions when
processing multiple binaries with the same name from different directories,
the output files are organized in subdirectories named after the hash of the
input binary's directory path:

  `<bazel-bin>/<package_path>/<target_name>/<hash(binary_dir)>/<binary_name>.sym`

For example, if the rule is instantiated as `extract_symbols` in `emulator/`
and processes `bin/launcher`, the output will be at:
  `bazel-bin/emulator/extract_symbols/<hash(bin)>/launcher.sym`

These files are returned in the `DefaultInfo` provider of the rule.

### Packaging
`breakpad_symbols_pkg` runs `breakpad_symbols` and then `symbol_zipper`, which
writes the symbol files into a zip with the layout that symbol servers and
`minidump_stackwalk` expect:

  `<module_name>/<debug_id>/<module_name>.sym`

`//symbol_tools:upload_symbols` uploads such a zip to a symbol server.
"""

load("@bazel_skylib//lib:paths.bzl", "paths")
load(
    "@goldfish_build//rules/native:debug.bzl",
    "DebugSymbolsSetInfo",
    "FissionPackageSetInfo",
    "collect_fission_package_aspect",
    "collect_pdb_aspect",
    "gen_dsym_aspect",
)
load("@rules_pkg//pkg:providers.bzl", "PackageVariablesInfo")

visibility(["public"])

def windows_path(p):
    # type: (string) -> string
    return p.replace("/", "\\")

def _maybe_executable(file):
    # type: (File) -> bool
    if not file.extension:  # Assume files with no extension are executables.
        return True
    if file.extension in ["so", "dylib", "exe", "dll"]:
        return True
    stem, extension = paths.split_extension(file.basename)
    if extension[1:].isdigit() and stem.endswith(".so"):
        # liba.so.1
        return True
    return False

def _breakpad_symbols_impl(ctx):
    """Extracts symbols from binaries using dump_syms.

    This function iterates over a list of binaries, uses `dump_syms` to
    generate a `.sym` file for each binary, and returns a `DefaultInfo` provider
    containing the generated symbol files.

    Args:
        ctx: The rule context.

    Returns:
        A `DefaultInfo` provider containing the generated symbol files.
    """
    is_windows = ctx.target_platform_has_constraint(ctx.attr._target_windows[platform_common.ConstraintValueInfo])

    # Windows symbol extraction (PE/PDB) requires the Microsoft DIA (Debug Interface Access) SDK,
    # which is a COM-based API only available on Windows. We disable symbol extraction
    # when targeting Windows if we are not running on a Windows execution environment
    # (detected by the absence of the .exe extension on the dump_syms tool).
    if is_windows and not ctx.executable._dump_syms.path.endswith(".exe"):
        return DefaultInfo(files = depset())

    split_symbol_lookup = {}
    for binary in ctx.attr.binaries:
        if DebugSymbolsSetInfo in binary:
            symbol_set = binary[DebugSymbolsSetInfo]
            if symbol_set.dsym:
                for symbol in symbol_set.dsym.to_list():
                    split_symbol_lookup[symbol.executable_file] = ("dsym", symbol.original_executable_file, symbol.dsym_bundle)
            if symbol_set.pdb:
                for symbol in symbol_set.pdb.to_list():
                    split_symbol_lookup[symbol.executable_file] = ("pdb", symbol.original_executable_file, symbol.pdb_file)
        if FissionPackageSetInfo in binary:
            symbol_set = binary[FissionPackageSetInfo]
            if symbol_set.fission_package:
                for symbol in symbol_set.fission_package.to_list():
                    split_symbol_lookup[symbol.executable_file] = ("dwp", symbol.original_executable_file, symbol.dwp_file)

    output_files = []
    ignored_suffixes = tuple(ctx.attr.ignore_paths_with_suffix)

    for candidate in ctx.files.binaries:
        if ignored_suffixes and candidate.path.endswith(ignored_suffixes):
            continue

        if candidate not in split_symbol_lookup and not _maybe_executable(candidate):
            continue

        input_file = candidate
        input_files = [input_file]
        prepend_args = []
        append_args = []
        if input_file in split_symbol_lookup:
            symbol_type, original_executable, split_symbol = split_symbol_lookup[input_file]
            input_file = original_executable or input_file
            input_files = [input_file, split_symbol]
            if symbol_type == "dsym":
                prepend_args.extend(["-g", split_symbol.path])
            elif symbol_type == "dwp":
                append_args.append(split_symbol.dirname)
            elif symbol_type == "pdb":
                input_file = split_symbol
                prepend_args.append("--i")  # Generate INLINE/INLINE_ORIGIN records, only valid when reading PDBs
        elif input_file.extension in ["exe", "dll"]:
            prepend_args.append("--pe")  # No PDB available - read from PE instead.

        output_name = str(
            hash(candidate.dirname),
        ) + "/" + paths.replace_extension(candidate.basename, ".sym")
        output_file = ctx.actions.declare_file(output_name)
        output_files.append(output_file)

        if ctx.target_platform_has_constraint(
            ctx.attr._target_windows[platform_common.ConstraintValueInfo],
        ):
            ctx.actions.run(
                mnemonic = "ExtractBreakpadSymbols",
                outputs = [output_file],
                inputs = input_files,
                executable = ctx.executable._dump_syms,
                tools = ctx.attr._dump_syms[DefaultInfo].default_runfiles.files,
                arguments = prepend_args + [
                    "--f",  # Output to:
                    windows_path(output_file.path),
                    windows_path(input_file.path),
                ] + append_args,
            )
        else:
            ctx.actions.run(
                mnemonic = "ExtractBreakpadSymbols",
                outputs = [output_file],
                inputs = input_files,
                executable = ctx.executable._dump_syms,
                tools = ctx.attr._dump_syms[DefaultInfo].default_runfiles.files,
                arguments = prepend_args + [
                    "-d",  # Generate INLINE/INLINE_ORIGIN records
                    "-m",  # Handle multiple symbols at same address, if any.
                    "-f",  # Output to:
                    output_file.path,
                    input_file.path,
                ] + append_args,
            )

    return DefaultInfo(files = depset(output_files))

# Define the rule
breakpad_symbols = rule(
    implementation = _breakpad_symbols_impl,
    fragments = ["platform"],
    attrs = {
        "binaries": attr.label_list(
            allow_files = True,
            mandatory = True,
            doc = "The list of binaries to extract symbols from.",
            aspects = [
                gen_dsym_aspect,
                collect_fission_package_aspect,
                collect_pdb_aspect,
            ],
        ),
        "ignore_paths_with_suffix": attr.string_list(
            doc = "Suffixes of binary paths that should cause the binary to be ignored.",
        ),
        "_dump_syms": attr.label(
            default = Label("//:dump_syms"),
            executable = True,
            cfg = "exec",
            doc = "The dump_syms executable. Defaults to //:dump_syms.",
        ),
        "_target_windows": attr.label(default = "@platforms//os:windows"),
    },
)

def _substitute_package_variables(ctx, attribute_value):
    """Expands `{name}` and `$(name)` in `attribute_value`.

    Values come from `ctx.var` and from the optional `package_variables`
    attribute. Taken from rules_pkg (pkg/private/util.bzl).

    Args:
      ctx: The rule context.
      attribute_value: The string to expand.

    Returns:
      The expanded string.
    """
    if not attribute_value:
        return attribute_value

    if type(attribute_value) != "string":
        fail("attempt to substitute package_variables in the attribute value %s which is not a string" % attribute_value)
    vars = dict(ctx.var)
    if ctx.attr.package_variables:
        package_variables = ctx.attr.package_variables[PackageVariablesInfo]
        vars.update(package_variables.values)

    # Map $(var) to {var}, then let format() substitute. The loop counts "$("
    # so that unrelated parentheses are left alone.
    for _ in range(attribute_value.count("$(")):
        if attribute_value.find(")") == -1:
            fail("mismatched variable declaration")

        attribute_value = attribute_value.replace("$(", "{", 1)
        attribute_value = attribute_value.replace(")", "}", 1)

    return attribute_value.format(**vars)

def _symbol_zipper_impl(ctx):
    """Packages Breakpad symbol files into a zip archive.

    The archive uses the layout that symbol servers and `minidump_stackwalk`
    expect:

        <module_name>/<debug_id>/<module_name>.sym

    Args:
        ctx: The rule context.

    Returns:
        A list containing a `DefaultInfo` provider with the output zip file.
    """
    output_name = _substitute_package_variables(ctx, ctx.attr.package_file_name)
    default_output = ctx.outputs.out
    output_file = ctx.actions.declare_file(output_name)
    ctx.actions.symlink(output = default_output, target_file = output_file)

    all_inputs = ctx.files.symbols

    args = ctx.actions.args()
    args.add("-o", output_file.path)
    args.add("-c", str(ctx.attr.compression_level))
    args.add("-t", "315532800")  # 1980-01-01, the earliest time a zip can store.
    args.add("--sevenzip", ctx.executable._sevenzip.path)
    args.add_all([input.path for input in all_inputs])
    args.set_param_file_format("multiline")
    args.use_param_file("@%s")

    ctx.actions.run(
        mnemonic = "SymbolZip",
        inputs = all_inputs,
        executable = ctx.executable._symbol_zipper_exe,
        tools = [ctx.attr._sevenzip[DefaultInfo].files_to_run],
        arguments = [args],
        outputs = [output_file],
        env = {
            "LANG": "en_US.UTF-8",
            "LC_CTYPE": "UTF-8",
            "PYTHONIOENCODING": "UTF-8",
            "PYTHONUTF8": "1",
            "TZ": "UTC",
        },
        use_default_shell_env = True,
    )
    return [DefaultInfo(files = depset([output_file]))]

symbol_zipper = rule(
    implementation = _symbol_zipper_impl,
    attrs = {
        "symbols": attr.label_list(
            allow_files = True,
            mandatory = True,
            doc = "The list of symbol files.",
        ),
        "compression_level": attr.int(
            default = 1,
            doc = "The compression level to use (0-9). 0 is uncompressed, 1 is fastest.",
        ),
        "package_file_name": attr.string(
            mandatory = True,
            doc = "The name of the zip file. `{name}` and `$(name)` expand to `package_variables` and make variables.",
        ),
        "package_variables": attr.label(
            doc = "A target that provides `PackageVariablesInfo` for `package_file_name`.",
            providers = [PackageVariablesInfo],
        ),
        "out": attr.output(
            doc = """output file name. Default: name + ".zip".""",
            mandatory = True,
        ),
        "_symbol_zipper_exe": attr.label(
            default = Label("//symbol_tools:symbol_zipper"),
            allow_files = True,
            executable = True,
            cfg = "exec",
            doc = "The symbol_zipper executable.",
        ),
        "_sevenzip": attr.label(
            default = Label("@sevenzip//:7za"),
            executable = True,
            cfg = "exec",
            doc = "The 7za executable.",
        ),
    },
)

def breakpad_symbols_pkg(name, binaries, package_file_name, package_variables = None, ignore_paths_with_suffix = None, compression_level = 1):
    """Creates a zip file with breakpad symbols.

    This macro first extracts symbols from the given binaries using the
    `breakpad_symbols` rule. Then, it uses `symbol_zipper` to package the
    extracted symbols into a zip file.

    Args:
        name: The name of the rule.
        binaries: The list of binaries to extract symbols from.
        package_file_name: The name of the output zip file.
        package_variables: A target that provides `PackageVariablesInfo` for
            `package_file_name`. Optional.
        ignore_paths_with_suffix: A list of suffixes that should cause the binary to be ignored.
        compression_level: The compression level (0-9) to use for the zip archive. Defaults to 1.
    """
    extract = name + "_extract"
    breakpad_symbols(
        name = extract,
        tags = ["manual"],
        binaries = binaries,
        ignore_paths_with_suffix = ignore_paths_with_suffix or [],
    )
    symbol_zipper(
        name = name,
        out = name + ".zip",
        symbols = [extract],
        tags = ["manual"],
        compression_level = compression_level,
        package_file_name = package_file_name,
        package_variables = package_variables,
    )
