"""Bridge from the ``logging`` system to a Qt signal (built in prompt 08).

This replaces the legacy stdout-redirection hack: a ``logging.Handler`` will emit a Qt
signal on each record so the log panel updates safely from any thread.
"""

from __future__ import annotations

# TODO(prompt-08): implement ``QtLogHandler`` (logging.Handler -> Qt signal).
