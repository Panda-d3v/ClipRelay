from contextlib import asynccontextmanager

import httpx
import pytest

from cliprelay.api import create_app
from cliprelay.config import MIB, Settings


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def asgi_client(settings):
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        yield client


@pytest.fixture
async def client(tmp_path):
    async with asgi_client(Settings(tmp_path, max_upload_bytes=2 * MIB)) as test_client:
        yield test_client
