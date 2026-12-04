"""
Decisión del Comité para la empresa (03/12/2026): la empresa ve la decisión
firmada de SUS solicitudes y descarga el acta (otorgada o no) y, si se
otorgó, el certificado. Bases falsas: nunca toca la base real.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from core.database import get_db
from core.security import get_current_user
from modules.comite import decision_empresa
from modules.comite.comite_acta_service import ComiteActaService

EMPRESA = {"id_usuario": str(uuid4()), "role_name": "Empresa", "nombre": "ACME"}


def _fila(**cambios):
    fila = {
        "id_solicitud": uuid4(), "numero_radicado": "SOL-2026-000006", "estado": "Aprobada",
        "empresa": "ACME", "norma_codigo": "ISO-9001", "norma_nombre": "Calidad",
        "accion": "aprobar", "comentario": "Cumple todos los requisitos.",
        "fecha_decision": datetime(2026, 12, 3, tzinfo=timezone.utc), "acta_version": 1,
        "fecha_firma": datetime(2026, 12, 3, 20, tzinfo=timezone.utc), "firmante": "Juan",
        "id_certificado": uuid4(), "codigo_verificacion": "CS-2026-000002", "estado_certificado": "VIGENTE",
        "fecha_emision": None, "fecha_vencimiento": None, "certificado_firmado": True,
        "id_apelacion": None, "apelacion_radicado": None, "apelacion_estado": None,
        "apelacion_fallo": None, "apelacion_acta": False,
    }
    fila.update(cambios)
    return fila


def test_aprobada_con_certificado_firmado_se_puede_descargar():
    d = decision_empresa.preparar(_fila())
    assert d["resultado"] == "aprobada" and d["texto_resultado"] == "Certificación otorgada"
    assert d["certificado"]["disponible"] is True and d["acta_disponible"] is True
    assert d["puede_apelar"] is False


def test_aprobada_con_certificado_sin_firmar_avisa_que_falta_la_firma():
    d = decision_empresa.preparar(_fila(estado_certificado="PENDIENTE_FIRMA", certificado_firmado=False))
    assert d["certificado"]["disponible"] is False
    assert "firma" in d["certificado"]["estado"]


def test_no_aprobada_da_el_acta_y_permite_apelar():
    d = decision_empresa.preparar(_fila(accion="rechazar", estado="Rechazada", id_certificado=None))
    assert d["resultado"] == "no_aprobada" and d["texto_resultado"] == "Certificación no otorgada"
    assert d["certificado"] is None and d["acta_disponible"] is True
    assert d["puede_apelar"] is True


def test_no_aprobada_con_apelacion_ya_presentada_no_se_apela_otra_vez():
    d = decision_empresa.preparar(_fila(accion="rechazar", estado="Rechazada", id_certificado=None,
                                        id_apelacion=uuid4(), apelacion_estado="EN_REVISION"))
    assert d["puede_apelar"] is False and d["apelacion"]["en_tramite"] is True


def test_rechazada_y_aprobada_por_apelacion():
    d = decision_empresa.preparar(_fila(accion="rechazar", estado="Aprobada", id_apelacion=uuid4(),
                                        apelacion_estado="APROBADA", apelacion_fallo=False, apelacion_acta=True))
    assert d["resultado"] == "aprobada" and d["por_apelacion"] is True
    assert d["certificado"]["disponible"] is True and d["apelacion"]["acta_disponible"] is True


def test_la_consulta_solo_trae_solicitudes_de_mi_empresa_y_con_acta_firmada():
    sql = decision_empresa.SQL_DECISIONES
    assert "user_empresa" in sql and "ue.estado = 'Activo'" in sql
    assert "ON acta.estado = 'FIRMADA'" in sql
    assert "'reabrir-dictamen'" in sql  # solo la decisión de la ronda vigente


class Sesion:
    def __init__(self, filas):
        self.filas = filas
        self.params = []

    async def execute(self, consulta, params=None):
        self.params.append(params or {})
        resultado = MagicMock()
        filas = [f for f in self.filas if not params or "id_solicitud" not in params
                 or str(f["id_solicitud"]) == params["id_solicitud"]]
        resultado.mappings.return_value.all.return_value = filas
        resultado.mappings.return_value.first.return_value = filas[0] if filas else None
        return resultado


def _cliente(usuario, sesion):
    from main import app

    async def _db():
        yield sesion

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: usuario
    return app, TestClient(app)


def test_la_empresa_lista_sus_decisiones_y_descarga_el_acta(monkeypatch):
    fila = _fila()
    monkeypatch.setattr(ComiteActaService, "descargar_firmada", AsyncMock(return_value=(b"%PDF-acta", 1)))
    sesion = Sesion([fila])
    app, cliente = _cliente(EMPRESA, sesion)
    try:
        lista = cliente.get("/api/empresa/decisiones-comite/")
        acta = cliente.get(f"/api/empresa/decisiones-comite/{fila['id_solicitud']}/acta")
        ajena = cliente.get(f"/api/empresa/decisiones-comite/{uuid4()}/acta")
    finally:
        app.dependency_overrides.clear()
    assert lista.status_code == 200 and lista.json()["total"] == 1
    assert sesion.params[0]["id_usuario"] == EMPRESA["id_usuario"]
    assert acta.status_code == 200 and acta.content == b"%PDF-acta"
    assert "attachment" in acta.headers["content-disposition"]
    # Una solicitud que no es suya (o sin decisión firmada) no se revela.
    assert ajena.status_code == 404


@pytest.mark.parametrize("rol", ["Comité", "Coordinador", "Auditor"])
def test_solo_la_empresa_usa_estas_rutas(rol):
    app, cliente = _cliente({"id_usuario": str(uuid4()), "role_name": rol}, Sesion([]))
    try:
        respuesta = cliente.get("/api/empresa/decisiones-comite/")
    finally:
        app.dependency_overrides.clear()
    assert respuesta.status_code == 403
