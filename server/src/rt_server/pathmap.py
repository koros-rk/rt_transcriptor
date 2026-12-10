"""RT_PATH_MAP: client paths -> server paths, for clients that do not share the server's filesystem.

When rt-server runs in a container (or on another machine), a client knows a file by its own path,
for example /Users/me/rt-work/call.m4a, while the server sees the same file through a mount,
/work/call.m4a. RT_PATH_MAP lists such folder pairs:

    RT_PATH_MAP="/Users/me/rt-work=/work;/Users/me/Downloads=/downloads"

* entries are separated by ';', each is `client_prefix=server_prefix` (split at the first '=');
  both sides are absolute POSIX paths, without '..'; '/' itself cannot be mapped;
* a client path is normalized lexically first ('//', '.', '..' collapsed), then the longest client
  prefix that matches on whole path components is replaced: `/Users/me/rt-work` maps
  `/Users/me/rt-work/a.wav` but not `/Users/me/rt-workshop/a.wav`, and
  `/Users/me/rt-work/../secret` is normalized to `/Users/me/secret` first, so it is not mapped;
* a path that matches no entry is used unchanged (server paths keep working);
* matching is case-sensitive.

The map only rewrites the path. The result is checked exactly like any other path: resolved
(symlinks followed) and accepted only inside RT_ALLOWED_DIRS. Paths the server returns
(transcript `source`, messages, logs) are mapped back to the client's view.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass


class PathMapError(ValueError):
    pass


def _norm(p: str) -> str:
    n = posixpath.normpath(p)
    return "/" + n.lstrip("/") if n.startswith("//") else n  # normpath keeps a leading '//'


@dataclass(frozen=True)
class PathMap:
    pairs: tuple[tuple[str, str], ...] = ()  # (client, server), longest client prefix first

    @classmethod
    def parse(cls, spec: str) -> "PathMap":
        pairs: list[tuple[str, str]] = []
        for item in spec.split(";"):
            item = item.strip()
            if not item:
                continue
            client, sep, server = (s.strip() for s in item.partition("="))
            if not sep or not client.startswith("/") or not server.startswith("/"):
                raise PathMapError(f"RT_PATH_MAP entry {item!r}: expected /client/prefix=/server/prefix "
                                   "(absolute paths, ';' between entries)")
            if ".." in client.split("/") or ".." in server.split("/"):
                raise PathMapError(f"RT_PATH_MAP entry {item!r}: '..' is not allowed")
            c, s = _norm(client), _norm(server)
            if c == "/" or s == "/":
                raise PathMapError(f"RT_PATH_MAP entry {item!r}: '/' itself cannot be mapped")
            if any(c == pc for pc, _ in pairs):
                raise PathMapError(f"RT_PATH_MAP: client prefix {c} is listed twice")
            pairs.append((c, s))
        pairs.sort(key=lambda cs: len(cs[0]), reverse=True)
        return cls(tuple(pairs))

    def __bool__(self) -> bool:
        return bool(self.pairs)

    @staticmethod
    def _swap(path: str, pairs) -> str | None:
        n = _norm(path)
        for src, dst in pairs:
            if n == src or n.startswith(src + "/"):
                return dst + n[len(src):]
        return None

    def to_server(self, path: str) -> str:
        """Client path -> server path ('path' unchanged when no entry matches)."""
        if not self.pairs or not path.startswith("/"):
            return path
        return self._swap(path, self.pairs) or path

    def to_client(self, path: str) -> str:
        """Server path -> client path ('path' unchanged when no entry matches)."""
        if not self.pairs or not path.startswith("/"):
            return path
        back = sorted(((s, c) for c, s in self.pairs), key=lambda sc: len(sc[0]), reverse=True)
        return self._swap(path, back) or path

    def to_client_text(self, text: str) -> str:
        """Server paths inside free text (messages, log lines) -> client paths."""
        if not self.pairs or not text:
            return text
        back = sorted(((s, c) for c, s in self.pairs), key=lambda sc: len(sc[0]), reverse=True)
        rx = re.compile(r"(?<![\w/.-])(" + "|".join(re.escape(s) for s, _ in back) + r")(?=/|$|[^\w.-])")
        table = dict(back)
        return rx.sub(lambda m: table[m.group(1)], text)
