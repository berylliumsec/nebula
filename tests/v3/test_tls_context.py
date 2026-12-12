"""Per-request HTTP clients reuse one TLS context instead of rebuilding it."""

from tests.v3.async_test_support import anyio_backend as anyio_backend
import ssl
from unittest import mock

import pytest

from nebula.v3 import tls_context
from nebula.v3.providers import (
    ModelCapabilities,
    OpenAICompatibleProvider,
    ProviderConfig,
    ProviderKind,
)
from nebula.v3.runtime_ipc import RuntimeRpcClient

pytestmark = pytest.mark.anyio


def _count_context_builds():
    tls_context.shared_client_ssl_context()
    return mock.patch.object(
        ssl, "create_default_context", wraps=ssl.create_default_context
    )


async def test_provider_and_rpc_clients_build_no_ssl_context_per_request():
    provider = OpenAICompatibleProvider(
        ProviderConfig(
            id="remote",
            kind=ProviderKind.OPENAI_COMPATIBLE,
            base_url="https://provider.invalid",
            default_model="test-model",
            capabilities=ModelCapabilities(),
        )
    )
    with _count_context_builds() as built:
        for _ in range(3):
            async with provider._client({}):
                pass
            client = RuntimeRpcClient("unix:///tmp/nebula-test.sock", b"x" * 32)
            await client.close()
    assert built.call_count == 0


def test_shared_context_still_verifies_peers():
    context = tls_context.shared_client_ssl_context()
    assert context is tls_context.shared_client_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
