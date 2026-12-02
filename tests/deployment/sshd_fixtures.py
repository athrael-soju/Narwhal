"""An sshd-like server configuration for host tests."""

# bash runs a lone command in place of itself, as sshd's login shells do.
SSHD_LIKE = """#!/usr/bin/env python3
import os, subprocess, sys
helper = os.environ.get("SSH_ASKPASS")
if helper and subprocess.run([helper, "password:"], capture_output=True).stdout != %r:
    sys.exit(255)
shell = subprocess.Popen(["bash", "-c", sys.argv[-1]], start_new_session=True)
status = shell.wait()
sys.exit(255 if status < 0 else status)
"""
