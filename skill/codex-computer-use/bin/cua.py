#!/usr/bin/env python3
"""codex-computer-use: an MCP server and a CLI for OpenAI's Computer Use service.

    cua.py                   MCP server on stdio
    cua.py --call TOOL ...   one tool call from the command line (see --help)
    cua.py app-server ...    stand-in for `codex app-server`, which the service starts

The engine is the plain source in ../engine. Nothing here is generated.
"""

import os
import sys

# The engine may sit inside a signed app bundle: leave no bytecode beside it.
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "engine"))

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "app-server":
        from lib import appserver_shim
        sys.exit(appserver_shim.main(sys.argv))
    import server
    sys.exit(server.main())
