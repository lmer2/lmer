"""Runs one work-git service and ends its process group if the platform dies (#726).

Usage: python3 -I work_git_guard.py FD COMMAND...

FD is the read end of a pipe whose write end only the platform holds. The
kernel closes that end however the platform goes, SIGKILL and the OOM killer
included, and the read here then sees EOF and kills this guard's group: the
service and every process it started. Run as the group's leader by
:mod:`lmer_platform.work_git`, as a script so that it imports nothing but the
standard library.
"""

import os
import signal
import sys
import threading


def _end_group_at_eof(fd: int) -> None:
    while True:
        try:
            if not os.read(fd, 1):
                break
        except InterruptedError:
            continue
        except OSError:
            break
    os.killpg(0, signal.SIGKILL)


def main(argv: list) -> int:
    fd, command = int(argv[0]), argv[1:]
    os.set_inheritable(fd, False)
    # Python ignores SIGPIPE; git expects it at its default, as subprocess sets it.
    pid = os.posix_spawnp(command[0], command, os.environ, setsigdef=(signal.SIGPIPE, signal.SIGXFSZ))
    threading.Thread(target=_end_group_at_eof, args=(fd,), daemon=True).start()
    while True:
        try:
            _, status = os.waitpid(pid, 0)
            break
        except InterruptedError:
            continue
    code = os.waitstatus_to_exitcode(status)
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
