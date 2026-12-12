"""One verified TLS client context per process.

httpx builds a fresh ``ssl.SSLContext`` and reloads the CA bundle for every
client it constructs.  Provider calls and supervisor RPC clients are built per
request, so under load that setup took a measurable share of worker and
supervisor CPU.  An ``SSLContext`` holds no per-connection state and can be
shared by every client in the process.
"""

from __future__ import annotations

import ssl
from functools import lru_cache

import httpx


@lru_cache(maxsize=1)
def shared_client_ssl_context() -> ssl.SSLContext:
    """Return the context httpx would build by default, built once."""

    return httpx.create_ssl_context(trust_env=True)
