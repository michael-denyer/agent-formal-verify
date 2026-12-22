#!/usr/bin/python3
# Copyright (c) 2026 Michael Denyer
# SPDX-License-Identifier: GPL-3.0-only
"""Forward registered Python checks to the isolated trial's runner."""

import json
import os
import socket
import sys

tool = os.path.basename(sys.argv[0])
request = (
    json.dumps({"cwd": os.getcwd(), "tool": tool, "args": sys.argv[1:]}).encode()
    + b"\n"
)
if len(request) < 16384:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect("/run/afv/capture.sock")
            client.sendall(request)
            with client.makefile("rb") as response:
                result = json.loads(response.readline())
    except (OSError, ValueError) as error:
        print(f"trial command observer: {error}", file=sys.stderr)
        sys.exit(4)
    if result is not None:
        sys.stdout.write(result["stdout"])
        sys.stderr.write(result["stderr"])
        sys.exit(result["exit"])

executable = f"/usr/bin/{tool}"
os.execv(executable, [executable, *sys.argv[1:]])
