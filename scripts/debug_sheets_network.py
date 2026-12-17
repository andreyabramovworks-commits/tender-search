"""One-time diagnostic for the production Google Sheets route."""

import socket

from tender_search import sheets


for host in ("sheets.googleapis.com", "oauth2.googleapis.com"):
    print(host, [item[4][0] for item in socket.getaddrinfo(host, 443)])
