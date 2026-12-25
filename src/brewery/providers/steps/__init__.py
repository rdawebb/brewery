"""Steps package: a cask's `*_steps` stanzas and a formula's `post_install_steps`.

`context` resolves paths and templates; `files` holds the steps that act on files;
`formula` holds the ones only a formula can use; `runner` checks that steps can run
natively and runs them; entirely in-process, without `sandbox-exec`.
"""

from __future__ import annotations

from .context import Context, context, formula_context, scratch
from .runner import (
    INSTALLING,
    STAGES,
    UNINSTALLING,
    formula_unsupported,
    needs_sudo,
    run_stage,
    run_steps,
    steps,
    unsupported,
)

__all__ = [
    "INSTALLING",
    "STAGES",
    "UNINSTALLING",
    "Context",
    "context",
    "formula_context",
    "formula_unsupported",
    "needs_sudo",
    "run_stage",
    "run_steps",
    "scratch",
    "steps",
    "unsupported",
]
