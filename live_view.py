#!/usr/bin/env python3
"""Watch Mercy live: what is said to her, what every lobe does, and what she says.

It follows the tracer's file as she writes it, so you see it happen, not a
summary afterwards. It only reads; it changes nothing about her.

Use it next to her:
  window 1:  MERCY_TRACE=1 python _mercy_chat_daemon.py
  window 2:  python live_view.py            (or: python live_view.py <trace.jsonl>)
  window 3:  python _mercy_say.py "Hi Mercy"

Add --all to also see every message carried between lobes and every beat.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _trace_path(args: list) -> Path:
    named = [a for a in args if not a.startswith("--")]
    if named:
        return Path(named[0])
    configured = os.environ.get("MERCY_TRACE")
    if configured and configured not in ("1", "true", "yes"):
        return Path(configured)
    from runtime_paths import runtime_dir
    return runtime_dir() / "trace.jsonl"


def _clock(record: dict) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(record.get("ts")))) + \
            f".{int((float(record.get('ts')) % 1) * 1000):03d}"
    except Exception:
        return "--:--:--.---"


# What was passed on and hasn't come back yet: (to, step) -> when, and how
# much the other lobes handled in the meantime (so you see nobody waited).
_out: dict = {}


def _line(record: dict, everything: bool) -> str:
    """One trace record in plain words, or "" to leave it out."""
    kind = record.get("kind")
    r = record
    if kind == "handled":
        for out in _out.values():
            out["handled"] += 1
            out["lobes"].add(r.get("lobe"))
    if kind == "passed_on":
        _out[(r.get("to"), str(r.get("step")))] = {"at": float(r.get("ts") or 0), "handled": 0, "lobes": set()}
        return f"    {r.get('from_lobe')} passed {r.get('what')!r} on to {r.get('to')} (doesn't wait)"
    if kind == "passed_back":
        out = _out.pop((r.get("from_lobe"), str(r.get("step"))), None)
        if out is None:
            return f"    {r.get('from_lobe')} passed its take on {r.get('what')!r} back to {r.get('to')}"
        ms = round((float(r.get("ts") or 0) - out["at"]) * 1000, 1)
        lobes = sorted(str(l) for l in out["lobes"] if l)
        return (f"    {r.get('from_lobe')} passed its take on {r.get('what')!r} back to {r.get('to')} "
                f"({ms} ms later; meanwhile {out['handled']} messages were handled by "
                f"{len(lobes)} lobes: {', '.join(lobes) or 'none'})")
    if kind == "echo_not_redone":
        return f"    {r.get('lobe')} did NOT redo its take: {r.get('because')} shared again but nothing it uses changed"
    if kind == "boot":
        return f"MERCY BOOTED  lobes running on their own: {', '.join(r.get('running_on_own') or [])}"
    if kind == "turn_start":
        return f"\n>>> YOU SAID: {r.get('text')!r}"
    if kind == "turn_end":
        reply = r.get("reply") or ""
        if reply:
            return f"<<< MERCY SAID: {reply!r}   ({r.get('ms')} ms)"
        why = r.get("blank_cause") or "no reason recorded"
        return f"<<< MERCY SAID NOTHING   ({r.get('ms')} ms)   why: {why}" + \
            (f"\n    CRASHED: {r.get('error')}" if r.get("error") else "")
    if kind == "shared":
        what = ", ".join(r.get("what") or []) or "nothing"
        return f"    {r.get('from_lobe')} shared its take -> {len(r.get('to') or [])} lobes  [{what}]"
    if kind == "redid_take":
        return f"    {r.get('lobe')} redid its take (new from {r.get('because')})"
    if kind == "settled":
        return f"    --- she settled on the moment ---"
    if kind == "acted_on_settled":
        return f"    {r.get('lobe')} acted on its final take ({r.get('acts')} things done outside itself)"
    if kind == "waiting_for_signals":
        return f"    {r.get('lobe')} is WAITING for {', '.join(r.get('waiting_for') or [])}"
    if kind == "announce":
        heard = ", ".join(r.get("to") or []) or "nobody listening"
        return f"    {r.get('from')} announced {r.get('topic')!r} -> {heard}"
    if kind == "executive_bid":
        return f"    bid: {r.get('lobe')} -> {r.get('impulse')!r} (strength {round(float(r.get('strength') or 0), 3)})"
    if kind == "executive_decided":
        return f"    EXECUTIVE CONTROL chose {r.get('purpose')!r} (score {r.get('score')})"
    if kind == "reply_attempt":
        return f"    Language tried {r.get('sentence')!r}: " + ("OK" if r.get("ok") else f"sent back ({r.get('reason')})")
    if kind == "lobe_crashed":
        return f"!!! {r.get('lobe')} CRASHED on {r.get('msg_type')}: {r.get('error')}"
    if kind == "uncaught_error":
        return f"!!! UNCAUGHT ERROR in {r.get('where')}: {r.get('error')}"
    if kind in ("act_failed", "share_failed", "tell_failed"):
        return f"!!! {kind.replace('_', ' ').upper()}: {r.get('lobe')} {r.get('error') or r.get('message')}"
    if kind == "printed_warning":
        return f"    (printed) {r.get('line')}"
    if kind == "message" and r.get("outcome") in ("CRASHED", "NOT_UNDERSTOOD", "REJECTED", "NO_RECEIVER", "NO_ANSWER"):
        return f"!!! {r.get('from')} -> {r.get('to')} [{r.get('type')}] {r.get('outcome')}: {r.get('receiver_message')}"
    if everything:
        if kind == "message":
            return f"      {r.get('from')} -> {r.get('to')} [{r.get('type')}] {r.get('outcome')}"
        if kind == "state_shared":
            return f"      {r.get('from_lobe')} shared how it is right now"
        if kind == "handled" and r.get("msg_type") == "beat":
            return f"      beat: {r.get('lobe')}"
    return ""


class _Show:
    """How the lines reach you. On GitHub, what is said to her and what she
    says back stand out on their own, and everything her lobes do in between
    is folded underneath (click it to open it), live as it happens."""

    def __init__(self) -> None:
        self.github = bool(os.environ.get("GITHUB_ACTIONS"))
        self.folded = False
        self.turn = 0
        self.counts: dict = {}
        self.problems: list = []

    def _fold(self, title: str) -> None:
        if self.github and not self.folded:
            print(f"::group::{title}", flush=True)
            self.folded = True

    def _unfold(self) -> None:
        if self.github and self.folded:
            print("::endgroup::", flush=True)
            self.folded = False

    def record(self, record: dict, text: str) -> None:
        kind = record.get("kind")
        if not self.github:
            if text:
                print(f"{_clock(record)} {text}", flush=True)
            return
        if kind == "turn_start":
            self._unfold()
            self.turn += 1
            self.counts, self.problems = {}, []
            print("", flush=True)
            print("=" * 78, flush=True)
            print(f"{_clock(record)}  MESSAGE {self.turn} -- YOU SAID: {record.get('text')!r}", flush=True)
            print("=" * 78, flush=True)
            self._fold(f"What her lobes did with message {self.turn} (click to open)")
            return
        if kind == "turn_end":
            self._unfold()
            reply = record.get("reply") or ""
            if reply:
                print(f"{_clock(record)}  MERCY SAID: {reply!r}   ({record.get('ms')} ms)", flush=True)
            else:
                print(f"{_clock(record)}  MERCY SAID NOTHING   ({record.get('ms')} ms)", flush=True)
                print(f"               why: {record.get('blank_cause') or 'no reason recorded'}", flush=True)
            c = self.counts
            print(f"               her lobes: {c.get('shared', 0)} shares, {c.get('redid_take', 0)} redos, "
                  f"{c.get('echo_not_redone', 0)} echoes skipped, {c.get('passed_on', 0)} pass-ons, "
                  f"{c.get('executive_bid', 0)} bids  (open the fold above to see each one)", flush=True)
            for problem in self.problems:
                print(f"               {problem}", flush=True)
            return
        if kind:
            self.counts[kind] = self.counts.get(kind, 0) + 1
        if not text:
            return
        if text.startswith("!!!"):
            self.problems.append(text)
        self._fold(f"What her lobes did after message {self.turn} (click to open)" if self.turn
                   else "Her lobes starting up (click to open)")
        print(f"{_clock(record)} {text}", flush=True)


def main(args: list) -> int:
    everything = "--all" in args
    path = _trace_path(args)
    show = _Show()
    print(f"Watching {path}  (Ctrl-C to stop)")
    while not path.exists():
        time.sleep(0.2)
    with path.open("r", encoding="utf-8") as fh:
        fh.seek(0, os.SEEK_END)  # from now on: what happens while you watch
        print("Live. Talk to her and it shows up here.\n")
        pending = ""
        while True:
            chunk = fh.readline()
            if not chunk:
                time.sleep(0.05)
                continue
            pending += chunk
            if not pending.endswith("\n"):
                continue
            line, pending = pending, ""
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            show.record(record, _line(record, everything))


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        pass
