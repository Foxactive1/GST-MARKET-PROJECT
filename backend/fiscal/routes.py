"""Protected, read-only endpoints for the opt-in fiscal module."""
from flask import current_app, jsonify
from flask_jwt_extended import get_jwt_identity, jwt_required

from .. import db
from ..models import User


def register_routes(blueprint):
    @blueprint.get("/status")
    @jwt_required()
    def fiscal_status():
        user = db.session.get(User, get_jwt_identity())
        if not user or not user.active:
            return jsonify(error="Sessão inválida."), 401
        if user.role != "admin":
            return jsonify(error="Acesso restrito a administradores."), 403

        provider = current_app.config.get("FISCAL_PROVIDER") or None
        return jsonify(
            module="fiscal",
            enabled=True,
            emission_enabled=bool(
                current_app.config.get("FISCAL_EMISSION_ENABLED", False)
            ) and False,
            environment=current_app.config.get(
                "FISCAL_ENVIRONMENT", "homologation"
            ),
            provider=provider,
            provider_configured=False,
            integration_state="not_implemented",
            message=(
                "Módulo fiscal habilitado em modo de preparação. "
                "Emissão de documentos ainda não está disponível."
            ),
        ), 200
