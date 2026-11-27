#!/usr/bin/env python3
"""Bundle this project into its only runnable form: one self-contained file.

`server.py`, `lib/` and `tools/` are build inputs. The product is the single file
written to `skill/codex-computer-use/bin/cua.py`, which embeds every module, the
JavaScript bridge and the app-server shim, and runs on a stdlib Python 3.9+ with
no project files present.

    python3 tools/build-single-file.py                 # -> skill/codex-computer-use/bin/cua.py
    python3 tools/build-single-file.py --out /tmp/cua.py

The generated file keeps its sources readable in place (raw string literals), so
it can be reviewed without running the bundler again. It also answers
`--unpack DIR`, which writes the embedded sources back out for diffing.
"""

import argparse
import os
import stat
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import config  # noqa: E402 - needs ROOT on sys.path
# The skill directory *is* the distribution: one artifact, no copy to keep in sync.
DEFAULT_OUT = os.path.join(ROOT, "skill", "codex-computer-use", "bin", "cua.py")

# Embedded, and executed by the bundle, in this order: a module must come after
# every module it imports (config first; guard needs vendor_fetch).
MODULES = ["config", "vendor_fetch", "guard", "repl", "dialog", "policy", "browser", "mcp_stdio",
           "daemon", "appserver_shim"]
DATA_FILES = ["bridge.js"]
EXTRA_SOURCES = ["server.py"]

DELIM = "'''"


def read_source(relative):
    path = os.path.join(ROOT, relative)
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    if DELIM in text:
        raise SystemExit(
            "cannot embed %s: it contains %s, which would terminate the literal"
            % (relative, DELIM))
    if text.endswith("\\"):
        raise SystemExit("cannot embed %s: it ends with a backslash" % relative)
    return text


def build(out_path, header_id):
    header = HEADER % {"build_id": header_id, "version": config.VERSION}
    blocks = []          # (key, source)
    for name in MODULES:
        blocks.append(("lib/%s.py" % name, read_source("lib/%s.py" % name)))
    for name in DATA_FILES:
        blocks.append(("lib/%s" % name, read_source("lib/%s" % name)))
    for name in EXTRA_SOURCES:
        blocks.append((name, read_source(name)))
    blocks.append(("lib/__init__.py", read_source("lib/__init__.py")))

    parts = []
    parts.append(header)
    parts.append("_SOURCES = {}\n\n")
    for key, source in blocks:
        parts.append("_SOURCES[%r] = r%s%s%s\n\n" % (key, DELIM, source, DELIM))
    parts.append("_MODULE_ORDER = %r\n" % MODULES)
    parts.append(BOOTSTRAP)

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("".join(parts))
    os.chmod(out_path, os.stat(out_path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Fail the build rather than ship something that cannot even be parsed.
    with open(out_path, "r", encoding="utf-8") as fh:
        compile(fh.read(), out_path, "exec")
    return out_path


HEADER = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""codex-computer-use — single-file build.

GENERATED FILE. Do not edit; edit the sources under lib/ and server.py, then run
`python3 tools/build-single-file.py`.

Exposes OpenAI's Computer Use service to any MCP host (or plain shell), without
the Codex desktop app running and without the 314 MB `codex` CLI:

    MCP host --stdio--> this file --js eval--> node_repl --unix socket--> service

Two entry points share this one file, selected by argv[1]:

    <this file> ...                MCP server on stdio (also --preflight, --status,
                                   --call, --list-tools, --install-agent, --daemon, ...)
    <this file> app-server ...     stand-in for `codex app-server`, which the
                                   Computer Use service spawns.

Reviewing it: every embedded source is a readable raw string literal below, and
`<this file> --unpack DIR` writes them all back out as separate files.

Credentials: the embedded app-server shim answers authentication queries with
empty values by default and never reads ~/.codex/auth.json. See CUA_SHIM_AUTH.
"""

import os
import sys
import types

BUILD_ID = "%(build_id)s"
VERSION = "%(version)s"

'''


BOOTSTRAP = '''
# ---------------------------------------------------------------------------
# bootstrap
# ---------------------------------------------------------------------------

def _install_lib_package():
    """Register the embedded sources as a real `lib` package in sys.modules.

    This is what lets the sources keep their original absolute and relative
    imports (`from lib import config`, `from . import config`) unchanged.
    """
    if "lib" in sys.modules and getattr(sys.modules["lib"], "__cua_bundled__", False):
        return sys.modules["lib"]

    package = types.ModuleType("lib")
    package.__path__ = []
    package.__cua_bundled__ = True
    sys.modules["lib"] = package

    for name in _MODULE_ORDER:
        key = "lib/%s.py" % name
        module = types.ModuleType("lib." + name)
        module.__package__ = "lib"
        module.__file__ = key
        sys.modules["lib." + name] = module
        setattr(package, name, module)
        exec(compile(_SOURCES[key], key, "exec"), module.__dict__)

    # Pieces that normally come from sibling files on disk.
    sys.modules["lib.repl"].BRIDGE_SOURCE = _SOURCES["lib/bridge.js"]
    sys.modules["lib.config"].SELF_PATH = os.path.realpath(os.path.abspath(sys.argv[0]))
    return package


def _run_server():
    _install_lib_package()
    module = types.ModuleType("__main__")
    module.__file__ = os.path.abspath(sys.argv[0])
    module.__package__ = None
    sys.modules["__main__"] = module
    exec(compile(_SOURCES["server.py"], "codex-computer-use", "exec"), module.__dict__)
    return 0


def _run_shim(argv):
    _install_lib_package()
    return sys.modules["lib.appserver_shim"].main(argv)


def _unpack(destination):
    written = []
    for key, source in sorted(_SOURCES.items()):
        target = os.path.join(destination, key)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(source)
        written.append(target)
    for target in written:
        print(target)
    print("\\n%d files written to %s" % (len(written), destination))
    return 0


def _dispatch():
    argv = sys.argv
    if len(argv) > 1 and argv[1] == "app-server":
        return _run_shim(argv)
    if len(argv) > 1 and argv[1] == "--unpack":
        return _unpack(argv[2] if len(argv) > 2 else os.path.join(os.getcwd(), "unpacked"))
    return _run_server()


if __name__ == "__main__":
    sys.exit(_dispatch())
'''


def main():
    parser = argparse.ArgumentParser(description="Bundle this project into one file")
    parser.add_argument("--out", default=DEFAULT_OUT, help="output path")
    args = parser.parse_args()
    build_id = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    path = build(args.out, build_id)
    size = os.path.getsize(path)
    sources = len(MODULES) + len(DATA_FILES) + len(EXTRA_SOURCES) + 1
    print("wrote %s (%d sources, %.0f KB)" % (path, sources, size / 1024.0))

    print("  direct:   %s --status" % path)
    print("  as codex: %s app-server --listen stdio://" % path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
