"""MN Dev Console — CS2-style in-game overlay for the mod launcher.

Spawned via runtime_hooks.py --dev-console (same Frida session as other hooks).
Can also run standalone: python dev_console.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback

import frida

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _log(msg: str) -> None:
    line = str(msg)
    print(line, flush=True)
    for base in (os.environ.get("MNM_APP_DIR"), SCRIPT_DIR,
                 os.path.dirname(SCRIPT_DIR)):
        if not base:
            continue
        try:
            with open(os.path.join(base, "dev_console.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def load_draw_c() -> str:
    path = os.path.join(SCRIPT_DIR, "dev_console_draw.c")
    with open(path, encoding="utf-8") as f:
        return f.read()


def build_dev_console_js() -> str:
    js_path = os.path.join(SCRIPT_DIR, "dev_console.js")
    with open(js_path, encoding="utf-8") as f:
        return f.read()


def wait_for_process(name: str, timeout: float = 120.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            return frida.attach(name)
        except frida.ProcessNotFoundError:
            time.sleep(0.25)
    raise TimeoutError(f"{name} not found within {timeout}s")


def main() -> None:
    ap = argparse.ArgumentParser(description="MN Dev Console (standalone)")
    ap.add_argument("--process", default="ninja.exe")
    args = ap.parse_args()

    _log("Waiting for " + args.process + "...")
    try:
        session = wait_for_process(args.process)
    except Exception as e:
        _log("Attach failed: " + str(e))
        return

    _log("Attached.")
    script = session.create_script(build_dev_console_js())

    def on_msg(message, _data):
        if message.get("type") == "error":
            _log("[frida] " + str(message.get("description", message)))
            return
        p = message.get("payload") or {}
        t = p.get("type", "")
        if t in ("dc_info", "dc_error"):
            _log(("ERR " if t == "dc_error" else "") + p.get("msg", ""))

    script.on("message", on_msg)
    try:
        script.load()
    except Exception as e:
        _log("Script load failed: " + str(e))
        _log(traceback.format_exc())
        return

    _log("Dev console active. Launch game window — press C in menu or level.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            script.unload()
        except Exception:
            pass
        try:
            session.detach()
        except Exception:
            pass


if __name__ == "__main__":
    main()