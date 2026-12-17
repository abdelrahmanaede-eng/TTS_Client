"""Command-bus decorator for ``ActivityTracker`` methods.

Kept outside the Cython-compiled package on purpose: the native release build
compiles ``tracker.py`` to a ``.pyd``, and a nested wrapper function created by
Cython is a built-in method that does not bind ``self`` when assigned back to
the class. This plain-Python decorator returns a real function, so the wrapper
keeps normal method binding and ``functools.wraps`` identity.
"""

from __future__ import annotations

import functools
from typing import Any, Callable


def command(method: Callable[..., Any]) -> Callable[..., Any]:
    """Execute a tracker method on the single command-bus owner thread.

    Re-entrant calls (a handler calling another handler) run inline because the
    bus recognises its owner; calls made while the bus is not running also run
    inline, which is how the unit tests drive the tracker directly.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        return self._bus.invoke(method, self, *args, **kwargs)

    return wrapper
