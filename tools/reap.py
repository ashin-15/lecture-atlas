#!/usr/bin/env python3
"""Run a command and return only once every process it started, directly or not, has ended.

Desktop services and WebKit helpers outlive the private session that started them and write into the
temporary HOME while they shut down, so removing it right away can fail with "Directory not empty".

Usage: reap.py COMMAND [ARG...]   (Linux)
"""

import ctypes
import os
import subprocess
import sys

PR_SET_CHILD_SUBREAPER = 36


def main():
    # Orphaned descendants are handed to this process instead of init, so it can wait for them.
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
        sys.exit(f"reap.py: cannot adopt orphaned processes: {os.strerror(ctypes.get_errno())}")
    code = subprocess.Popen(sys.argv[1:]).wait()
    while True:
        try:
            os.wait()
        except ChildProcessError:
            break
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
