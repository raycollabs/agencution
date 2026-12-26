"""Sample: Permit lake.example:443. CONNECT lake.example:443 gives 200. CONNECT example.com:443 gives 403."""
import ipaddress
import os
import select
import socket
import socketserver
import urllib.parse


def names(key: str) -> set[str]:
    return {item for item in os.environ.get(key, "").split(",") if item}


ALLOW, PRIVATE = names("ALLOW"), names("PRIVATE")


def dial(target: str) -> socket.socket:
    # Sample: lake.example resolves to 169.254.169.254. Refuse it. A listed private host is permitted.
    host, port = target.rsplit(":", 1)
    for family, kind, proto, _, address in socket.getaddrinfo(host, int(port), type=socket.SOCK_STREAM):
        if target in PRIVATE or ipaddress.ip_address(address[0]).is_global:
            peer = socket.socket(family, kind, proto)
            peer.settimeout(10)
            peer.connect(address)
            return peer
    raise PermissionError("address")


class Handler(socketserver.StreamRequestHandler):
    timeout = 60
    rbufsize = 0

    def handle(self) -> None:
        # Sample: Send CONNECT with an address that is not listed. Answer 403 and close.
        try:
            method, address, _ = self.rfile.readline(8192).decode("ascii").split()
            headers = []
            while (line := self.rfile.readline(8192)) not in (b"\r\n", b"\n", b""):
                headers.append(line)
                if len(headers) > 100:
                    return
            if method == "CONNECT":
                target, first = address.lower(), b""
            else:
                url = urllib.parse.urlsplit(address)
                if url.scheme != "http" or not url.hostname:
                    raise PermissionError("scheme")
                target = f"{url.hostname}:{url.port or 80}"
                path = urllib.parse.urlunsplit(("", "", url.path or "/", url.query, ""))
                drop = (b"host:", b"connection:", b"proxy-")
                kept = [h for h in headers if not h.lower().startswith(drop)]
                first = b"".join([f"{method} {path} HTTP/1.1\r\nHost: {url.netloc}\r\n".encode(),
                                  *kept, b"Connection: close\r\n\r\n"])
            if target not in ALLOW:
                raise PermissionError("host")
            peer = dial(target)
        except (OSError, ValueError) as error:
            # Sample: lake.example is permitted and does not answer. Send 502. The box can try again.
            refused = isinstance(error, (PermissionError, ValueError))
            code = b"403 Forbidden" if refused else b"502 Bad Gateway"
            self.wfile.write(b"HTTP/1.1 " + code + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        with peer:
            if first:
                peer.sendall(first)
            else:
                self.wfile.write(b"HTTP/1.1 200 OK\r\n\r\n")
            both = [self.connection, peer]
            while ready := select.select(both, [], [], 330)[0]:
                for item in ready:
                    data = item.recv(65536)
                    if not data:
                        return
                    (peer if item is self.connection else self.connection).sendall(data)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True


if __name__ == "__main__":
    Server(("0.0.0.0", 3128), Handler).serve_forever()  # noqa: S104
