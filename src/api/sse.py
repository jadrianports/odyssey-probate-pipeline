"""Owns `GET /jobs/{id}/events` (API-05, native `fastapi.sse`) -- filled by a later plan."""

from __future__ import annotations

from fastapi import APIRouter

from src.common.logging import get_logger

logger = get_logger(__name__)
router = APIRouter()
