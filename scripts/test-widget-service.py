#!/usr/bin/env python3
"""Load the widget and its service in Quickshell on a bar that hosts neither.

Omarchy hands plugin services only to its built-in bar. On a replacement or
cloned bar, serviceFor() always answers null, so this runs the real QML there
with Omarchy's own bar and shell facades. It needs Quickshell and Omarchy's
shell source (OMARCHY_PATH), but no compositor.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parent.parent
SHELL = Path(os.environ.get("OMARCHY_PATH", "/usr/share/omarchy")) / "shell"
CHECKS = 19
TIMEOUT = 90
# Offscreen Qt has no layer shell. Expose loaded pages through this stub.
KEYBOARD_PANEL = """import QtQuick
Item {
  visible: open && !!(owner && owner.service && owner.service.ready)
  width: contentWidth
  height: contentHeight
  property var anchorItem; property var owner; property var bar; property bool open
  property var focusTarget; property real contentWidth; property real contentHeight
  function fittedContentWidth(width) { return width }
  function fittedContentHeight(height) { return height }
}
"""


def descendants(pid):
    parents = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except OSError:
            continue
        parents.setdefault(int(fields[1]), []).append(int(stat.parent.name))
    found, queue = [], [pid]
    while queue:
        children = parents.get(queue.pop(), [])
        found += children
        queue += children
    return found


def samplers(pid):
    count = 0
    for child in descendants(pid):
        try:
            command = Path(f"/proc/{child}/cmdline").read_bytes()
        except OSError:
            continue
        count += b"omastats-sampler" in command or b"sampler.py" in command
    return count


@unittest.skipUnless(shutil.which("quickshell") and SHELL.is_dir(),
                     "needs quickshell and the Omarchy shell source")
class WidgetServiceTests(unittest.TestCase):
    def test_widget_finds_its_service_on_any_bar(self):
        with tempfile.TemporaryDirectory(prefix="omastats-widget.") as work:
            config = Path(work) / "config"
            (config / "Ui").mkdir(parents=True)
            for name in ("Commons", "services"):
                (config / name).symlink_to(SHELL / name)
            for source in (SHELL / "Ui").iterdir():
                if source.name != "KeyboardPanel.qml":
                    (config / "Ui" / source.name).symlink_to(source)
            (config / "Ui/KeyboardPanel.qml").write_text(KEYBOARD_PANEL)
            (config / "plugin").symlink_to(ROOT)
            shutil.copy(ROOT / "scripts/widget-service/shell.qml", config / "shell.qml")
            home, runtime = Path(work) / "home", Path(work) / "runtime"
            home.mkdir()
            runtime.mkdir(mode=0o700)
            log, output, running = Path(work) / "log", "", None
            with log.open("wb") as sink:
                process = subprocess.Popen(
                    ["quickshell", "-p", str(config), "--no-color"],
                    env={
                        "PATH": os.environ["PATH"], "LANG": "C.UTF-8", "HOME": str(home),
                        "XDG_RUNTIME_DIR": str(runtime), "QS_DISABLE_CRASH_HANDLER": "1",
                        "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software",
                    },
                    stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
                )
            try:
                deadline = time.monotonic() + TIMEOUT
                while time.monotonic() < deadline and "OMASTATS-DONE" not in output:
                    ended = process.poll() is not None
                    output = log.read_text(errors="replace")
                    if running is None and "OMASTATS-SAMPLERS" in output:
                        running = samplers(process.pid)
                    if ended:
                        break
                    time.sleep(0.1)
            finally:
                process.kill()
                process.wait()
        results = {}
        for line in output.splitlines():
            if "OMASTATS-TEST " in line:
                result = json.loads(line.split("OMASTATS-TEST ", 1)[1])
                results[result["name"]] = result["ok"]
        self.assertIn("OMASTATS-DONE", output)
        for name, ok in results.items():
            with self.subTest(name):
                self.assertTrue(ok, output)
        self.assertEqual(len(results), CHECKS, output)
        self.assertEqual(running, 1, "two widgets must share one sampler")
        self.assertNotRegex(output, r"TypeError|ReferenceError|Binding loop")


if __name__ == "__main__":
    unittest.main()
