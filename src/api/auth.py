"""Owns `POST /token` (OAuth2 password flow, API-06) -- filled by Plan 02."""

from __future__ import annotations

from fastapi import APIRouter

from src.common.logging import get_logger

logger = get_logger(__name__)
router = APIRouter()
