"""Wave-0 smoke test (04-01-PLAN.md): the FastAPI skeleton boots under
`TestClient` and serves its own auto-docs (D-30)."""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.requires_postgres, pytest.mark.requires_redis]


def test_app_boots_and_serves_docs(api_client):
    docs_response = api_client.get("/docs")
    assert docs_response.status_code == 200

    openapi_response = api_client.get("/openapi.json")
    assert openapi_response.status_code == 200
    assert openapi_response.json()["info"]["title"] == "Odyssey Probate API"
