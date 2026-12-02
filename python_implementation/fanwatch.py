"""
Linux fanotify sensor (ctypes, no extra packages).

Adds what inotify/watchdog cannot give:
  * canary READ detection: every open() in the sandbox waits for our verdict
  * the real PID of the process that opened or wrote a file

Needs CAP_SYS_ADMIN. start() returns False where unavailable (Windows, macOS,
unprivileged Linux) and the daemon carries on with watchdog only.

The reader thread must never block: it answers permission requests for the
daemon's own file access too. Slow work is handed to the caller via a queue.
"""
import ctypes
import os
import struct
import sys
import threading

FAN_CLOSE_WRITE = 0x00000008
FAN_OPEN_PERM = 0x00010000
FAN_EVENT_ON_CHILD = 0x08000000
FAN_CLASS_CONTENT = 0x00000004
FAN_CLOEXEC = 0x00000001
FAN_MARK_ADD = 0x00000001
FAN_ALLOW, FAN_DENY = 0x01, 0x02
AT_FDCWD = -100

EVENT = struct.Struct("IBBHQii")   # len, vers, reserved, metadata_len, mask, fd, pid
RESPONSE = struct.Struct("iI")     # fd, response


def start(directory, on_open, on_write):
    """
    on_open(path, pid)         -> True to DENY the open. Must return quickly.
    on_write(path, data, pid)  -> called after another process wrote a file.
    """
    if not sys.platform.startswith("linux"):
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    libc.fanotify_mark.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.c_uint64,
                                   ctypes.c_int, ctypes.c_char_p]
    fan = libc.fanotify_init(FAN_CLASS_CONTENT | FAN_CLOEXEC, os.O_RDONLY)
    if fan < 0:
        print(f"[SYSTEM] fanotify unavailable: {os.strerror(ctypes.get_errno())}", flush=True)
        return False
    mask = FAN_OPEN_PERM | FAN_CLOSE_WRITE | FAN_EVENT_ON_CHILD
    if libc.fanotify_mark(fan, FAN_MARK_ADD, mask, AT_FDCWD, os.fsencode(directory)) < 0:
        print(f"[SYSTEM] fanotify_mark failed: {os.strerror(ctypes.get_errno())}", flush=True)
        os.close(fan)
        return False

    def loop():
        me = os.getpid()
        while True:
            buf = os.read(fan, 8192)
            offset = 0
            while offset + EVENT.size <= len(buf):
                length, _, _, _, ev_mask, fd, pid = EVENT.unpack_from(buf, offset)
                offset += length
                if fd < 0:
                    continue
                verdict = FAN_ALLOW
                try:
                    if pid != me:
                        path = os.readlink(f"/proc/self/fd/{fd}")
                        if ev_mask & FAN_OPEN_PERM and on_open(path, pid):
                            verdict = FAN_DENY
                        if ev_mask & FAN_CLOSE_WRITE:
                            on_write(path, os.pread(fd, 4096, 0), pid)
                except Exception as exc:  # never leave an opener hanging
                    print(f"[SYSTEM] fanotify handler error: {exc}", flush=True)
                finally:
                    if ev_mask & FAN_OPEN_PERM:
                        os.write(fan, RESPONSE.pack(fd, verdict))
                    os.close(fd)

    threading.Thread(target=loop, daemon=True, name="fanotify").start()
    return True
