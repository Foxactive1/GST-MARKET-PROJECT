"""Isolated fiscal module for GST Market.

This package intentionally exposes status only. Fiscal documents are not
issued until a provider adapter, certificate handling and homologation flow
are implemented and explicitly enabled.
"""
from flask import Blueprint

from .routes import register_routes

fiscal_bp = Blueprint("fiscal", __name__, url_prefix="/api/fiscal")
register_routes(fiscal_bp)
