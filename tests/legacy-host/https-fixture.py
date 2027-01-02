import http.server
import ssl
import sys
from functools import partial

root, cert, key = sys.argv[1:]
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(cert, key)
with http.server.ThreadingHTTPServer(
    ("127.0.0.1", 8443), partial(http.server.SimpleHTTPRequestHandler, directory=root)
) as server:
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
