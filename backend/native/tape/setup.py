"""Build the optional market-only kernel with the host CPython ABI."""

import sys

from setuptools import Extension, setup

crypto = {"win32": ["bcrypt"], "darwin": []}
setup(
    name="candlescope-replay-native",
    version="0.1.0",
    packages=[],
    ext_modules=[
        Extension(
            "_candlescope_tape",
            ["tape.c"],
            depends=["backtest.h", "replay.h"],
            optional=True,
            libraries=crypto.get(sys.platform, ["crypto"]),
            extra_compile_args=["/O2"] if sys.platform == "win32" else ["-O3"],
        ),
    ],
)
