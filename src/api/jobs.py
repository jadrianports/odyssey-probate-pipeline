"""Owns `POST /jobs`, `GET /jobs/{id}`, `GET /jobs` (API-01/API-02) -- filled by a later plan."""

from __future__ import annotations

from fastapi import APIRouter

from src.common.logging import get_logger

logger = get_logger(__name__)
router = APIRouter()
