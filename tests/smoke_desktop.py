"""Opt-in WebView2 startup and button check with misclassified Windows script types.

Run manually: .venv/Scripts/python.exe -m tests.smoke_desktop
"""
import logging
import mimetypes
import os
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import webview

import desktop


def wait_for(window, expression):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if window.run_js(expression):
            return
        time.sleep(0.1)
    raise AssertionError(f'Native UI did not reach: {expression}')


def main():
    original_window, original_app = webview.create_window, desktop.create_app
    passed = threading.Event()
    errors = []

    def create_app(directory):
        app = original_app(directory)
        # Exercise the installed-window controls without contacting the public update feed.
        app.state.updates = SimpleNamespace(check=lambda: None)
        return app

    def create_window(*args, **kwargs):
        window = original_window(*args, hidden=True, focus=False, **kwargs)

        def on_loaded():
            try:
                wait_for(window, "!!document.querySelector('#send-button svg') && "
                                 "!!document.querySelector('#welcome-connect') && "
                                 "!document.getElementById('startup-help')")
                window.run_js("document.getElementById('settings-open').click()")
                wait_for(window, "document.getElementById('modal').open && "
                                 "!!document.getElementById('model-manager')")
                window.run_js("document.getElementById('modal-close').click()")
                wait_for(window, "!document.getElementById('updates-open').hidden")
                window.run_js("document.getElementById('updates-open').click()")
                wait_for(window, "document.getElementById('updates-dialog').open")
                passed.set()
            except Exception as exc:
                errors.append(exc)
            finally:
                watchdog.cancel()
                window.destroy()

        window.events.loaded += on_loaded
        watchdog = threading.Timer(40, window.destroy)
        watchdog.daemon = True
        watchdog.start()
        return window

    mimetypes.guess_type('app.js')
    with (
        tempfile.TemporaryDirectory() as directory,
        patch.dict(os.environ, {'PBI_DATA_DIR': directory}),
        patch.dict(mimetypes.types_map, {'.js': 'text/plain', '.mjs': 'application/octet-stream'}),
        patch.object(desktop, 'create_app', create_app),
        patch.object(webview, 'create_window', create_window),
        patch.object(sys, 'argv', ['desktop.py']),
    ):
        try:
            desktop.main()
        finally:
            logging.shutdown()
    if errors:
        raise errors[0]
    if not passed.is_set():
        raise RuntimeError('Desktop workspace did not start')
    print('NATIVE_STARTUP_OK', flush=True)


if __name__ == '__main__':
    main()
