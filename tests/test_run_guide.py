"""The shell blocks of the run guide are pasted as they are, so the first step is run as written."""
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

import proc_helpers as H

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "TASKBENCH_RUN_GUIDE.md"


@unittest.skipIf(os.name == "nt" or not (shutil.which("bash") and shutil.which("git")), "the guide is for bash on Linux")
class CodeStep(unittest.TestCase):
    def test_a_relative_work_folder_still_gives_a_usable_import_path(self):
        d = H.own_temp(self, "lacore-guidetest-")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t"}

        def run(*args):
            return subprocess.run(args, cwd=d, env=env, check=True, capture_output=True, text=True, timeout=60).stdout

        os.makedirs(os.path.join(d, "origin", "src"))
        Path(d, "origin", "src", "marker").write_text("x", encoding="utf-8")
        run("git", "init", "-q", "origin")
        run("git", "-C", "origin", "add", ".")
        run("git", "-C", "origin", "commit", "-qm", "c")
        commit = run("git", "-C", "origin", "rev-parse", "HEAD").strip()

        blocks = re.findall(r"```bash\n(.*?)```", GUIDE.read_text(encoding="utf-8"), re.S)
        script = blocks[0] + blocks[1]
        for placeholder, value in (("<작업_폴더>", "checkout"), ("<커밋_해시>", commit), ("<저장소_주소>", "origin")):
            self.assertIn(placeholder, script)
            script = script.replace(placeholder, value)
        path = run("bash", "-c", script + '\nprintf "\\n%s" "$PYTHONPATH"').rsplit("\n", 1)[-1]
        self.assertTrue(os.path.isabs(path), path)
        self.assertTrue(os.path.isfile(os.path.join(path, "marker")), path)


if __name__ == "__main__":
    unittest.main()
