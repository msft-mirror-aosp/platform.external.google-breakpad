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

"""Records the runfiles path of an executable in a file.

`sym_upload` has a different file name on each platform (`sym_upload_exe`,
`sym_upload_exe.exe`, `sym_upload_mac`). A tool that needs it reads this file
and passes the content to its runfiles library, so the tool does not have to
know the name.
"""

visibility("private")

def _rlocation_path(ctx, file):
    # External repositories have short paths that start with "../<repo>/".
    if file.short_path.startswith("../"):
        return file.short_path[len("../"):]
    return ctx.workspace_name + "/" + file.short_path

def _executable_rlocation_impl(ctx):
    target = ctx.attr.executable[DefaultInfo]
    executable = target.files_to_run.executable
    if not executable:
        fail("{} has no executable; point `executable` at a binary target.".format(ctx.attr.executable.label))

    out = ctx.actions.declare_file(ctx.label.name + ".rlocation")
    ctx.actions.write(out, _rlocation_path(ctx, executable) + "\n")
    runfiles = ctx.runfiles(files = [out]).merge(target.default_runfiles)
    return [DefaultInfo(files = depset([out]), runfiles = runfiles)]

executable_rlocation = rule(
    implementation = _executable_rlocation_impl,
    doc = "Writes `<name>.rlocation` with the runfiles path of `executable`, and adds the executable to runfiles.",
    attrs = {
        "executable": attr.label(
            mandatory = True,
            executable = True,
            cfg = "target",
            doc = "The binary whose runfiles path is recorded.",
        ),
    },
)
