"""PySide6 application shell entry point.

The real window, navigation, log panel, and worker wiring are built in prompt 08
(``08-gui-shell-and-logbus.md``). This skeleton only provides a ``main()`` so the
``photorganizer-gui`` console script resolves. Qt is imported lazily inside ``main`` so that
importing this module never requires a display.
"""

from __future__ import annotations

import logging
import sys


def main() -> int:
    """Launch the desktop application (skeleton).

    Returns a process exit code. Qt imports happen here, not at module import time.
    """
    logging.getLogger("photorganizer.gui")
    # TODO(prompt-08): create QApplication, build the main window + log bus, exec().
    sys.stderr.write("photorganizer-gui: the PySide6 interface is not built yet (see prompt 08).\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
