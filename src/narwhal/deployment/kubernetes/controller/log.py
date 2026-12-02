"""The logger every controller module writes to; operators filter on its name."""

from __future__ import annotations

import logging

log = logging.getLogger("narwhal.kubernetes_controller")
