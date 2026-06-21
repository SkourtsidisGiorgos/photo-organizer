"""Threading helpers to run core operations off the Qt UI thread (built in prompt 08).

Provides the QThread/QRunnable wrapper and a ``QtProgressReporter`` that turns
:mod:`photorganizer.events` callbacks into Qt signals delivered on the main thread.
"""

from __future__ import annotations

# TODO(prompt-08): implement the worker + QtProgressReporter (signals, cooperative cancel).
