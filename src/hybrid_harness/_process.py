"""Noninteractive children must not allocate a console in a windowless Windows host."""

import subprocess

# Redirecting standard streams alone still allows Windows to create and focus a console.
BACKGROUND_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
