# Copyright 2026 Eugeniusz-Gienek
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service.kmsvnc", "resources", "lib"))
import kmsvnc_service as k  # noqa: E402

FAKE = """#!/bin/sh
echo "args: $*"
echo "pw: ${KMSVNC_PASSWORD:-<none>}"
if [ -f "$(dirname "$0")/fail" ]; then printf '\\033[31mERROR\\033[0m cannot open /dev/uinput\\n'; exit 1; fi
trap 'exit 0' TERM
while true; do sleep 0.1; done
"""


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.bin = os.path.join(self.dir, "bin")
        os.makedirs(self.bin)
        path = os.path.join(self.bin, "kmsvnc-x86_64")
        with open(path, "w") as f:
            f.write(FAKE)
        os.chmod(path, 0o644)
        self.now = [100.0]
        self.runner = k.Runner(self.bin, os.path.join(self.dir, "log"), machine="x86_64", clock=lambda: self.now[0])

    def tearDown(self):
        self.runner.stop()
        shutil.rmtree(self.dir)

    def log(self):
        with open(os.path.join(self.dir, "log")) as f:
            return f.read()

    def test_starts_with_password_out_of_the_command_line(self):
        self.runner.apply(k.Settings(port=5901, password="secret12", pointer="mouse", fps=25))
        self.runner.tick()
        time.sleep(0.3)
        self.assertTrue(self.runner.running())
        self.assertTrue(os.stat(os.path.join(self.bin, "kmsvnc-x86_64")).st_mode & stat.S_IXUSR)
        self.assertIn("args: --port 5901 --fps 25 --pointer mouse", self.log())
        self.assertIn("pw: secret12", self.log())

    def test_restarts_only_when_settings_change(self):
        self.runner.apply(k.Settings(password="a"))
        self.runner.tick()
        pid = self.runner.process.pid
        self.runner.apply(k.Settings(password="a"))
        self.runner.tick()
        self.assertEqual(pid, self.runner.process.pid)
        self.runner.apply(k.Settings(password="b"))
        self.runner.tick()
        self.assertNotEqual(pid, self.runner.process.pid)

    def test_waits_longer_after_each_quick_stop_and_says_why(self):
        open(os.path.join(self.bin, "fail"), "w").close()
        self.runner.apply(k.Settings(use_password=False))
        self.runner.tick()
        waits = []
        for _ in range(3):
            time.sleep(0.3)
            self.now[0] += 1
            self.runner.tick()
            waits.append(self.runner.next_try - self.now[0])
            self.now[0] = self.runner.next_try
            self.runner.tick()
        self.assertEqual([5, 15, 30], waits)
        self.assertEqual("ERROR cannot open /dev/uinput", self.runner.error)
        self.assertIn("pw: <none>", self.log())

    def test_off_stops_it(self):
        self.runner.apply(k.Settings())
        self.runner.tick()
        self.runner.apply(k.Settings(enabled=False))
        self.runner.tick()
        self.assertFalse(self.runner.running())

    def test_binary_for_the_cpu(self):
        for arch in ("aarch64", "armv7"):
            open(os.path.join(self.bin, "kmsvnc-" + arch), "w").close()
        self.assertEqual(["aarch64", "armv7"],
                         [os.path.basename(p)[7:] for p in k.binaries(self.bin, "aarch64")])
        self.assertEqual(["armv7"], [os.path.basename(p)[7:] for p in k.binaries(self.bin, "armv7l")])
        self.assertEqual([], k.binaries(self.bin, "riscv64"))
        # Built for this system (a LibreELEC package): that one
        open(os.path.join(self.bin, "kmsvnc"), "w").close()
        self.assertEqual("kmsvnc", os.path.basename(k.binaries(self.bin, "riscv64")[0]))

    def test_passwords(self):
        p = k.new_password()
        self.assertEqual(8, len(p))
        self.assertTrue(p.isalnum())
        self.assertNotEqual(p, k.new_password())


if __name__ == "__main__":
    unittest.main()
