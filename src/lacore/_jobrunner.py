"""Supervisor for one background job (see jobs.py). Standalone on purpose: it is started as `python -I <this file>`,
so it imports nothing from lacore. It runs the command with no shell, copies its output into a file that never grows
past `cap` bytes (the newest half is kept when it does), and writes the exit code to a file that appears only when the
command has ended - so a restarted host can tell "finished with code N" from "gone without a trace"."""
import os
import subprocess
import sys


def main(argv) -> int:
    out_path, exit_path, cap = argv[0], argv[1], int(argv[2])
    cmd = argv[3:]
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        with open(out_path, "ab") as f:
            f.write(f"could not start: {type(e).__name__}\n".encode())
        code = 127
    else:
        written = os.path.getsize(out_path) if os.path.exists(out_path) else 0
        f = open(out_path, "ab")
        try:
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                f.write(chunk)
                f.flush()
                written += len(chunk)
                if written > cap:
                    try:
                        f.close()
                        with open(out_path, "rb") as r:
                            keep = r.read()[-(cap // 2):]
                        with open(out_path, "wb") as w:
                            w.write(keep)
                        written = len(keep)
                    except OSError:
                        pass                                    # a reader holds it (Windows): rotate on the next chunk
                    f = open(out_path, "ab")
        finally:
            f.close()
        code = proc.wait()
    tmp = exit_path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)      # owner only, like the other job files
    with os.fdopen(fd, "w") as f:
        f.write(str(code))
    os.replace(tmp, exit_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
