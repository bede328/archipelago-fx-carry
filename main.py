"""Sandbox entrypoint: publish the bind receipt for scoring.

The make.fun sandbox runs this file with no network. It copies the
committed PREDICTED.json (the signed predicted.gg bind receipt) from
the repository root to /output/PREDICTED.json, byte for byte. When
run outside the sandbox (local check), it falls back to copying the
file next to this script into ./output/ so the behaviour can be
verified without the sandbox paths.
"""

import os
import shutil
import sys


def source_path():
    sandbox = "/bot/PREDICTED.json"
    if os.path.isfile(sandbox):
        return sandbox
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json")


def dest_path():
    if os.path.isdir("/output") or os.path.isdir("/bot"):
        return "/output/PREDICTED.json"
    out_dir = os.path.join(os.getcwd(), "output")
    os.makedirs(out_dir, exist_ok=True)
    return os.path.join(out_dir, "PREDICTED.json")


def main():
    src = source_path()
    dst = dest_path()
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    return 0


if __name__ == "__main__":
    sys.exit(main())
