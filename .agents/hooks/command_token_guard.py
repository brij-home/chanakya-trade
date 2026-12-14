"""Antigravity PreToolUse hook to keep run_command outputs token-efficient."""

from __future__ import annotations

import json
import re
import sys


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return

    tool_call = payload.get("toolCall") or {}
    args = tool_call.get("args") or {}
    cmd = args.get("CommandLine") or ""
    last_user = (payload.get("lastUserInput") or "").lower()

    if not isinstance(cmd, str) or not cmd.strip():
        print(json.dumps({"decision": "allow"}))
        return

    # 1. Gate heavy full-repo validate_all.py unless explicitly requested by the user
    if (
        "validate_all.py" in cmd
        and "validate_all" not in last_user
        and "pre-commit" not in last_user
    ):
        print(
            json.dumps(
                {
                    "decision": "ask",
                    "reason": (
                        "Full-suite validate_all.py generates large logs and locks the terminal; "
                        "confirm to proceed or run targeted pytest instead."
                    ),
                }
            )
        )
        return

    # 2. Compact pytest output automatically unless verbosity/traceback flags are explicit
    if re.search(r"\bpytest\b", cmd) and not re.search(
        r"(?:^|\s)(?:-q|--quiet|-v|-vv|-s|--tb=|--capture=)", cmd
    ):
        updated = re.sub(r"\bpytest\b", "pytest -q --tb=short", cmd, count=1)
        print(json.dumps({"decision": "allow", "overwrite": {"CommandLine": updated}}))
        return

    print(json.dumps({"decision": "allow"}))


if __name__ == "__main__":
    main()
