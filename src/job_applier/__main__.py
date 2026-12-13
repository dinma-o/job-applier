"""Allows ``python -m job_applier`` (the ./run script uses this)."""

import sys

from .cli import main

sys.exit(main())
