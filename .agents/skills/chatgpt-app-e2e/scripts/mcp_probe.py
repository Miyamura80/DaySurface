#!/usr/bin/env python3
"""Assertion oracle for the MCP-App e2e harness.

Analogue of Edison's edison_api.py, but DaySurface has no policy/sessions API,
so the verdict comes from two INDEPENDENT records - neither of which the model
can fake by what it says:
  1. the rendered ui:// iframe  (pw_result_<name>.json, written by Playwright from
     the real ChatGPT-app DOM) - proves the host rendered the app the server produced;
  2. the tool-call record       (the Codex session rollout under $CODEX_HOME/sessions
     that this drive created, path in pw_result["session"]) - the MCP calls the
     app's agent actually issued to /mcp and the results the server returned.

Usage:
  python3 mcp_probe.py assert <scenario.json>   # exit 0 PASS / 1 FAIL
  python3 mcp_probe.py calls <session.jsonl>    # print the calls/results parsed from a rollout
"""

import contextlib
import json
import os
import re
import sys

E2E_HOME = os.environ.get("E2E_HOME", os.path.expanduser("~/chatgpt-e2e"))


def _session_events(path: str) -> list[dict]:
    """Return {"event": "call"|"result", "tool": str, "ok": bool} rows from a rollout.

    Codex writes one JSON object per line. MCP calls show up in two shapes,
    depending on the build: an ``event_msg`` pair (``mcp_tool_call_begin`` /
    ``mcp_tool_call_end``, carrying ``invocation.{server,tool}``) and the
    model-facing ``response_item`` pair (``function_call`` named after the
    server-qualified tool, then ``function_call_output``). Read both: tool names
    are matched by substring, so either spelling satisfies ``tool_called``.
    """
    rows: list[dict] = []
    try:
        with open(path) as fh:
            lines = [json.loads(x) for x in fh if x.strip()]
    except (OSError, ValueError):
        return rows
    names: dict[str, str] = {}  # call_id -> tool, so an output names its call
    for line in lines:
        p = line.get("payload", line) if isinstance(line, dict) else {}
        if not isinstance(p, dict):
            continue
        kind = p.get("type")
        inv = p.get("invocation") or {}
        tool = inv.get("tool") or p.get("name") or names.get(p.get("call_id"), "")
        if p.get("call_id") and tool:
            names[p["call_id"]] = tool
        if kind in ("mcp_tool_call_begin", "function_call", "custom_tool_call"):
            rows.append({"event": "call", "tool": tool})
        elif kind == "mcp_tool_call_end":
            rows.append(
                {
                    "event": "result",
                    "tool": tool,
                    "ok": _end_ok(p.get("result")),
                    "text": _plain_text(p.get("result")),
                }
            )
        elif kind in ("function_call_output", "custom_tool_call_output"):
            rows.append(
                {
                    "event": "result",
                    "tool": tool,
                    "ok": _output_ok(p.get("output")),
                    "text": _plain_text(p.get("output")),
                }
            )
    return rows


def _plain_text(value: object) -> str:
    """The string values of a tool result, unescaped, joined by newlines.

    ``result_contains`` must match what the tool returned, not a JSON encoding
    of it (which escapes quotes and turns non-ASCII into ``\\uXXXX``). A Codex
    output is often a text blob holding the tool's JSON after a ``Wall time``
    header, so a string that parses as JSON is decoded and walked too.
    """
    parts: list[str] = []

    def walk(v: object) -> None:
        if isinstance(v, dict):
            for item in v.values():
                walk(item)
        elif isinstance(v, list):
            for item in v:
                walk(item)
        elif isinstance(v, str):
            parts.append(v)
            body = _WALL_TIME.sub("", v, count=1).strip()
            parsed: object = None
            if body[:1] in ("{", "["):
                with contextlib.suppress(ValueError):
                    parsed = json.loads(body)
            if parsed is not None:
                walk(parsed)

    walk(value)
    return "\n".join(parts)


def _end_ok(res: object) -> bool:
    """``mcp_tool_call_end.result`` is a Rust ``Result``: ``{"Ok": CallToolResult}``
    or ``{"Err": ...}``. A tool error is an ``Ok`` whose CallToolResult has
    ``isError: true`` - the server answered, but the call failed - so it must be
    looked for inside ``Ok``, not only at the top level."""
    if not isinstance(res, dict):
        return False
    inner = res.get("Ok")
    # Anything but a CallToolResult-shaped Ok (Err, {}, {"Ok": null}, a truncated
    # record) is not evidence that the call succeeded.
    if not isinstance(inner, dict) or not isinstance(inner.get("content"), list):
        return False
    return not inner.get("isError")


_WALL_TIME = re.compile(r"^Wall time: [0-9.]+ seconds\nOutput:\n?")


def _output_ok(output: object) -> bool:
    """Grade a ``function_call_output``, which carries no success flag.

    A failed call comes back as plain text in the same slot as a good one
    ("Error executing tool gmail_list_inbox", "MCP tool call requires approval,
    but approval policy is never"), so "an output arrived" proves nothing.
    Every tool under test returns a structured result (each ``@service`` has an
    output model), which Codex renders as one JSON object after a
    ``Wall time: ...\nOutput:`` header. Only that shape counts as a success.
    """
    if isinstance(output, list):
        text = "\n".join(
            part.get("text", "") for part in output if isinstance(part, dict)
        )
    elif isinstance(output, str):
        text = output
    else:
        return False
    body = _WALL_TIME.sub("", text, count=1).strip()
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    return isinstance(parsed, dict) and not parsed.get("isError")


def _interaction_fails(exp: dict, pw: dict) -> list[str]:
    """Grade scenario 2: a user-initiated click -> callServerTool -> re-render.

    The iframe's callServerTool goes app -> host -> /mcp without passing through
    the model, so this round-trip need not show up in the session rollout; the
    re-rendered DOM is the only proof, and only the server's real response can
    produce it.
    """
    if not exp.get("interaction_rendered"):
        return []
    fails = []
    if not pw.get("interacted"):
        fails.append(
            f"expected in-iframe interaction to re-render; pw interacted={pw.get('interacted')} "
            f"matched={pw.get('interact_matched')} missing={pw.get('interact_missing')}"
        )
    # A matched post-click DOM only proves a USER-initiated round-trip if a click
    # actually reached the app. If none did, the expected text was either already
    # on screen or arrived by some other path, and grading that as a pass is the
    # same silent green this tier exists to prevent - just on the click side
    # rather than the fill side. `False` is an observed non-delivery; `None` means
    # undetermined (e.g. the click swapped the frame) and must not fail the run.
    if pw.get("click_landed") is False:
        fails.append(
            "no click ever reached the app (click_landed=false), so a matched post-click DOM "
            f"cannot be attributed to a user-initiated round-trip; click_enabled={pw.get('click_enabled')}"
        )
    return fails


def assert_scenario(scenario_path: str) -> int:
    with open(scenario_path) as fh:
        sc = json.load(fh)
    name = os.path.basename(scenario_path).replace(".json", "")
    exp = sc.get("expect", {})
    fails = []

    # Both records hang off THIS drive's pw_result (run_test.sh deletes the old one).
    pw_path = os.path.join(E2E_HOME, f"pw_result_{name}.json")
    try:
        with open(pw_path) as fh:
            pw = json.load(fh)
    except (OSError, ValueError):
        pw = {}

    # --- record 1: the tool calls of the Codex session this drive created ---
    session = pw.get("session")
    new = _session_events(session) if session else []
    if not new:
        print(
            f"FAIL: no tool calls in a session created by this drive (session={session}); "
            "the GUI drive produced nothing to grade"
        )
        return 1
    calls = [e for e in new if e.get("event") == "call"]
    want_tool = exp.get("tool_called")
    # A result counts only if it came back for the tool under test (or, with no
    # tool named, for any call) - a shell call's output is not an /mcp round-trip.
    got_result = any(
        e.get("event") == "result"
        and e.get("ok")
        and (want_tool or "") in (e.get("tool") or "")
        for e in new
    )
    if want_tool and not any(want_tool in (c.get("tool") or "") for c in calls):
        fails.append(
            f"expected tool '{want_tool}' called; calls = {[c.get('tool') for c in calls]}"
        )
    if exp.get("round_trip", True) and not got_result:
        fails.append(
            "expected a tool result to return from /mcp (round-trip); none observed"
        )
    # What the tool under test returned, for a headless tool whose answer never
    # reaches the iframe: every string must appear in one successful result.
    want_result = exp.get("result_contains") or []
    if want_result and not any(
        e.get("event") == "result"
        and e.get("ok")
        and (want_tool or "") in (e.get("tool") or "")
        and all(t in (e.get("text") or "") for t in want_result)
        for e in new
    ):
        fails.append(
            f"expected a successful {want_tool or 'tool'} result containing {want_result}; none did"
        )

    # --- record 2: the rendered iframe (Playwright's DOM readout) ---
    if exp.get("app_rendered", True) and not pw.get("rendered"):
        fails.append(
            f"expected ui:// app rendered; pw rendered={pw.get('rendered')} "
            f"matched={pw.get('matched')} missing={pw.get('missing')} frames={pw.get('frames')}"
        )

    fails += _interaction_fails(exp, pw)

    # The input-plumbing diagnostics go on the ALWAYS-printed line, not only into
    # a failure. A leg that needed the native-setter fallback or a mid-flight
    # re-apply still passes, and silently: the harness drove the app harder than
    # a user could, which is worth knowing when the run is written up. Printing
    # them only on failure hides exactly the runs worth looking at. See issue #28.
    inputs = pw.get("inputs") or {}
    # A before-leg's repair counts too: it is the same harder-than-a-user drive.
    legs_reapplied = [
        leg.get("leg") for leg in pw.get("before_legs") or [] if leg.get("reapplied")
    ]
    degraded = (
        inputs.get("via") == "native-setter"
        or inputs.get("reapplied")
        or legs_reapplied
    )
    print(
        f"scenario {name}: tool_calls={[c.get('tool') for c in calls]} result_returned={got_result} "
        f"app_rendered={pw.get('rendered')} matched={pw.get('matched')} "
        f"interacted={pw.get('interacted')} interact_matched={pw.get('interact_matched')} "
        f"inputs={pw.get('inputs')} click_enabled={pw.get('click_enabled')} "
        f"click_landed={pw.get('click_landed')} app={pw.get('app_uri')}"
    )
    if degraded and not fails:
        print(
            "  DEGRADED: the inputs needed harness repair "
            f"(via={inputs.get('via')} reapplied={inputs.get('reapplied')} "
            f"before_legs_reapplied={legs_reapplied}) - a real user "
            "may not be able to drive this control; report this alongside the PASS"
        )
    if fails:
        for f in fails:
            print("  FAIL:", f)
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "assert" and len(sys.argv) > 2:
        sys.exit(assert_scenario(sys.argv[2]))
    elif cmd == "calls" and len(sys.argv) > 2:
        for row in _session_events(sys.argv[2]):
            print(json.dumps(row))
    else:
        print(__doc__)
        sys.exit(2)
