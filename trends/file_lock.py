"""Non-blocking exclusive lock on the first byte of an open file, on Windows and POSIX.

``try_lock`` raises OSError when another handle holds the lock. Windows uses
msvcrt byte-range locks; POSIX uses flock, which also excludes a second handle
of the same process, as msvcrt does.
"""

import os

if os.name == 'nt':
    import msvcrt

    def try_lock(handle):
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def unlock(handle):
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def try_lock(handle):
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def unlock(handle):
        fcntl.flock(handle, fcntl.LOCK_UN)
