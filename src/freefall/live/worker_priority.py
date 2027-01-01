"""Host scheduling hints for dedicated, non-interactive I/O threads."""

import ctypes

# sys/qos.h. Never promote a thread already running at lower priority.
_UTILITY = 0x11
_FOREGROUND = {0x15, 0x19, 0x21}


def configure_disk_worker() -> None:
    """Run storage below latency-sensitive event-loop work when supported.

    Only an executor initializer may call this. The thread is private to
    one live writer, so there is no priority change to the caller or the
    shared worker pool. Hosts without pthread QoS keep their own defaults.
    """
    try:
        native = ctypes.CDLL(None)
        current = native.qos_class_self
        current.restype = ctypes.c_uint
        current.argtypes = []
        if current() not in _FOREGROUND:
            return
        adjust = native.pthread_set_qos_class_self_np
        adjust.argtypes = [ctypes.c_uint, ctypes.c_int]
        adjust.restype = ctypes.c_int
        # An unsupported hint must never make the pool unusable.
        adjust(_UTILITY, 0)
    except (AttributeError, OSError, TypeError, ctypes.ArgumentError):
        return
