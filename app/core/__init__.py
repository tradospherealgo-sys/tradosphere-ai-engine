"""Core production hardening utilities: redacted logging, security and soak telemetry.

Submodules are imported directly (``from app.core.telemetry import ...``).
This package deliberately does not import them eagerly: ``app.config`` imports
``app.core.security`` and ``app.core.telemetry`` imports ``app.config``, so an
eager import here creates an import cycle whenever ``app.config`` is the first
module loaded.
"""
