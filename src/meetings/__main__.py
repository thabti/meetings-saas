#!/usr/bin/env python3
"""Meetings' one entry point: python -X utf8 -I <app>/src/meetings <command> [args]

    python src/meetings status | start | stop | restart | open | logs | restore | reset | upgrade | uninstall | version
                                              the `meetings` command (src/meetings/system/cli.py)
    python src/meetings server.py                 the dashboard
    python src/meetings mcp_server.py             the MCP server for AI apps (stdio)
    python src/meetings service.py install        the background service
    python src/meetings enrich.py --missing       any job, by its script name (src/meetings/core/scripts.py lists them)

The background service, the work queue, the installers and the `meetings` command all start the app this way.
"""
import os
import runpy
import sys

PKG = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(PKG)
sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != PKG]   # run as a folder: never import from inside it
sys.path.insert(0, ROOT)
from meetings.core import scripts  # noqa: E402

args = sys.argv[1:]
if args and args[0] in ("-h", "--help", "help"):
    print(__doc__ + "\nScripts:\n  " + "\n  ".join(sorted(scripts.SCRIPTS)))
elif args and args[0].endswith(".py"):
    try:
        module = scripts.module_for(args[0])
    except KeyError:
        sys.exit(f"unknown script: {args[0]} (python src/meetings --help lists them)")
    sys.argv = [args[0], *args[1:]]
    runpy.run_module(module, run_name="__main__", alter_sys=True)
else:
    from meetings.system import cli
    sys.exit(cli.main(args))
