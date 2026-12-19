#!/usr/bin/env python3
"""End-to-end check of the AI plumbing of an installed Meetings, with a stand-in Claude (tools/fake_ai.js; no network,
no AI, needs node). Used by CI on macOS, Linux and Windows; stdlib only.

    python tools/e2e_ai.py --app <installed app folder>                 AI calls through the app's own code
    python tools/e2e_ai.py --app <app> --port 8775                      ... and one real job on a demo meeting

On Windows the stand-in is installed the way npm installs Claude Code (claude.cmd + node_modules/…/cli.js), so this
proves arguments full of quotes, & | < > ^ % and longer than cmd.exe's 8191 characters reach the tool intact.
Exits 1 on the first failure.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
NPM_SHIM = r"""@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0

IF EXIST "%dp0%\node.exe" (
  SET "_prog=%dp0%\node.exe"
) ELSE (
  SET "_prog=node"
  SET PATHEXT=%PATHEXT:;.JS;=;%
)

endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\node_modules\@anthropic-ai\claude-code\cli.js" %*
"""

# runs inside the app's own Python code (the installed package), with CLAUDE_BIN pointing at the stand-in
CHILD = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from meetings.core import jobs, llm
tricky = 'quotes " and \\ back, & amp | pipe <angle> ^caret %PATH% !bang! é ü 中文 — done'
schema = {"type": "object", "required": ["echo_schema", "echo_prompt", "answer"],
          "properties": {"echo_schema": {"type": "string", "description": tricky + " " + "x" * 9000},
                         "echo_prompt": {"type": "string"}, "answer": {"type": "string"}}}
prompt = "Summarise this. " + tricky + "\nline two"
data, _ = jobs.claude_json(prompt, schema, route_google=False, timeout=120)
assert data["echo_schema"] == json.dumps(schema), "the --json-schema argument was changed on the way"
assert data["echo_prompt"] == prompt, "the prompt was changed on the way"
print("  ok   jobs.claude_json: schema (%d chars) and prompt arrive intact" % len(json.dumps(schema)))
data, who = llm.run_json(prompt, schema, order=["claude"], timeout=120)
assert who == "claude" and data["echo_schema"] == json.dumps(schema) and data["echo_prompt"] == prompt, (who, data)
print("  ok   llm.run_json through Claude")
'''


def check(ok, what):
    print(("  ok   " if ok else "  FAIL ") + what, flush=True)
    if not ok:
        sys.exit(1)


def fake_claude(folder):
    """The stand-in, installed like the real thing would be on this system. Returns its path."""
    script = os.path.join(folder, "node_modules", "@anthropic-ai", "claude-code", "cli.js")
    os.makedirs(os.path.dirname(script))
    shutil.copy(os.path.join(HERE, "fake_ai.js"), script)
    if os.name == "nt":
        shim = os.path.join(folder, "claude.cmd")
        with open(shim, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(NPM_SHIM)
    else:
        shim = os.path.join(folder, "claude")
        with open(shim, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\nexec node "{script}" "$@"\n')
        os.chmod(shim, 0o755)
    return shim


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", required=True, help="the installed app folder (holds src/meetings)")
    ap.add_argument("--port", type=int, help="a running dashboard with the demo loaded: also run one real job")
    a = ap.parse_args()
    src = os.path.join(a.app, "src")
    check(os.path.isfile(os.path.join(src, "meetings", "__main__.py")), f"the app is at {a.app}")
    check(bool(shutil.which("node")), "node is available (the stand-in Claude needs it)")
    tmp = tempfile.mkdtemp(prefix="meetings-e2e-ai-")
    env = {**os.environ, "CLAUDE_BIN": fake_claude(tmp), "MEETINGS_LLM_ORDER": "claude"}
    r = subprocess.run([sys.executable, "-X", "utf8", "-I", "-c", CHILD, src], env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=300)
    print(r.stdout, end="")
    check(r.returncode == 0, "AI calls through the app's code" + (f"\n{r.stderr[-1500:]}" if r.returncode else ""))

    if a.port:
        with urllib.request.urlopen(f"http://127.0.0.1:{a.port}/api/data", timeout=60) as resp:
            meetings = json.load(resp).get("meetings") or []
        check(bool(meetings), f"the dashboard has meetings ({len(meetings)})")
        mid = meetings[0]["id"]
        r = subprocess.run([sys.executable, "-X", "utf8", "-I", os.path.join(src, "meetings"), "extract_actions.py",
                            mid, "--no-projects"], env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300)
        check(r.returncode == 0, f"a real job (extract_actions.py) on '{meetings[0]['title']}'"
              + (f"\n{r.stdout[-800:]}\n{r.stderr[-1500:]}" if r.returncode else ""))
    print("all AI end-to-end checks passed")


if __name__ == "__main__":
    main()
