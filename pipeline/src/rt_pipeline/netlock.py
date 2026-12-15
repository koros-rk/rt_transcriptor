"""Takes the network away from a child process that runs third-party model code.

Linux: a seccomp filter (kernel, no privileges needed, also inside Docker): every new socket is
refused, for the process and everything it starts, until it exits. macOS: the child is started under
`sandbox-exec` with a profile that denies the network. lock() then checks that it works, and the
model code is not imported when it does not.
"""

from __future__ import annotations

import ctypes
import errno
import platform
import shutil
import socket
import struct
import sys

# arch -> (AUDIT_ARCH, socket, io_uring_setup)
_LINUX = {"x86_64": (0xC000003E, 41, 425), "aarch64": (0xC00000B7, 198, 425)}
_PROFILE = "(version 1)(allow default)(deny network*)"


class NotLocked(RuntimeError):
    pass


def wrap(cmd: list[str]) -> list[str]:
    """Command line of the child: macOS needs the sandbox around it, Linux locks itself in lock()."""
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return ["sandbox-exec", "-p", _PROFILE, *cmd]
    return cmd


def _seccomp() -> None:
    try:
        arch, nr_socket, nr_uring = _LINUX[platform.machine()]
    except KeyError:
        raise NotLocked(f"no network filter for {platform.machine()}") from None
    load, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
    deny, allow = 0x00050000 | errno.EPERM, 0x7FFF0000
    prog = [(load, 0, 0, 4), (jeq, 0, 5, arch),     # another ABI (32-bit): its numbers differ -> refuse
            (load, 0, 0, 0), (jge, 3, 0, 0x40000000),  # x32 numbers -> refuse
            (jeq, 2, 0, nr_socket), (jeq, 1, 0, nr_uring),
            (ret, 0, 0, allow), (ret, 0, 0, deny)]
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *i) for i in prog))

    class Prog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]
    fprog = Prog(len(prog), ctypes.addressof(code))
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    if libc.prctl(38, 1, 0, 0, 0) or libc.prctl(22, 2, ctypes.addressof(fprog), 0, 0):  # no_new_privs, seccomp
        raise NotLocked(f"seccomp: {errno.errorcode.get(ctypes.get_errno(), '?')}")


def reachable() -> bool:
    """Can this process still use the network? A refused connection means yes, "not permitted" no."""
    for family, addr in ((socket.AF_INET, ("127.0.0.1", 9)), (socket.AF_INET6, ("::1", 9))):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(1)
                s.connect(addr)
            return True
        except PermissionError:
            continue
        except OSError as e:
            if e.errno not in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL):
                return True
    return False


def lock() -> None:
    """Call before any third-party code, while the process has one thread."""
    if sys.platform == "linux":
        _seccomp()
    if reachable():
        raise NotLocked("the network is still reachable")
