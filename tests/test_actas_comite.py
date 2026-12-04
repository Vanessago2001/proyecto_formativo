"""
Actas del Comité para el Coordinador y los miembros (03/12/2026).
Bases falsas: nunca toca la base real.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from core.database import get_db
from core.security import get_current_user
from modules.comite.comite_acta_service import ComiteActaService

COORDINADOR = {"id_usuario": str(uuid4()), "nombre": "Coordinación", "role_name": "Coordinador"}
MIEMBRO = {"id_usuario": str(uuid4()), "nombre": "Miembro", "role_name": "Comité"}
EMPRESA = {"id_usuario": str(uuid4()), "nombre": "ACME", "role_name": "Empresa"}


def _resultado(filas=None):
    resultado = MagicMock()
    filas = filas or []
    resultado.mappings.return_value.all.return_value = filas
    resultado.mappings.return_value.first.return_value = filas[0] if filas else None
    return resultado


class Sesion:
    def __init__(self, actas=None, acta=None, visible=True):
        self.actas = actas or []
        self.acta = acta
        self.visible = visible
        self.sql: list[str] = []
        self.params: list = []

    async def execute(self, consulta, params=None):
        sql = str(consulta)
        self.sql.append(sql)
        self.params.append(params or {})
        if "AS impedimento" in sql:
            return _resultado([{"impedimento": None}])
        if "AS visible" in sql:
            return _resultado([{"visible": self.visible}])
        if "FROM comite_acta ca" in sql and "WHERE ca.id_acta" in sql:
            return _resultado([self.acta] if self.acta else [])
        if "FROM comite_acta ca" in sql:
            return _resultado(self.actas)
        if "FROM apelacion_acta aa" in sql:
            return _resultado([])
        return _resultado()


def _cliente(usuario, sesion):
    from main import app

    async def _db():
        yield sesion

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: usuario
    return app, TestClient(app)


def _acta(**cambios):
    acta = {"id_acta": uuid4(), "id_solicitud": uuid4(), "version": 1, "estado": "FIRMADA",
            "fecha_generacion": datetime.now(timezone.utc), "fecha_firma": datetime.now(timezone.utc),
            "dictamen": "Aprobado", "codigo": "SOL-1", "empresa": "ACME", "nit": "900", "norma": "ISO-9001",
            "firmante": "Líder", "genero": "Líder", "lider_nombre": "Líder", "huella_pdf": "h"}
    acta.update(cambios)
    return acta


def test_el_coordinador_ve_todas_las_actas():
    sesion = Sesion(actas=[_acta(), _acta(estado="GENERADA", fecha_firma=None)])
    app, cliente = _cliente(COORDINADOR, sesion)
    try:
        datos = cliente.get("/comite/actas").json()
    finally:
        app.dependency_overrides.clear()
    assert [a["descargable"] for a in datos["actas"]] == [True, False]
    # Sin regla de imparcialidad ni de membresía para el Coordinador.
    consulta = next(s for s in sesion.sql if "FROM comite_acta ca" in s)
    assert "comite_expediente_miembro" not in consulta


def test_el_miembro_solo_ve_las_de_su_comite():
    sesion = Sesion(actas=[_acta()])
    app, cliente = _cliente(MIEMBRO, sesion)
    try:
        assert cliente.get("/comite/actas").status_code == 200
    finally:
        app.dependency_overrides.clear()
    consulta = next(s for s in sesion.sql if "FROM comite_acta ca" in s)
    assert "comite_expediente_miembro" in consulta and "asignacion_lider_comite la" in consulta
    apelaciones = next(i for i, s in enumerate(sesion.sql) if "FROM apelacion_acta aa" in s)
    assert sesion.params[apelaciones]["solo_asignadas"] is True


def test_descarga_del_acta_firmada(monkeypatch):
    acta = _acta()
    monkeypatch.setattr(ComiteActaService, "_leer_pdf", AsyncMock(return_value=b"%PDF-acta"))
    app, cliente = _cliente(COORDINADOR, Sesion(acta=acta))
    try:
        respuesta = cliente.get(f"/comite/actas/{acta['id_acta']}/pdf")
    finally:
        app.dependency_overrides.clear()
    assert respuesta.status_code == 200 and respuesta.content == b"%PDF-acta"


@pytest.mark.parametrize(("acta", "usuario", "visible", "codigo"), [
    (None, "COORDINADOR", True, 404),                                         # no existe
    ({"estado": "GENERADA", "fecha_firma": None}, "COORDINADOR", True, 409),  # sin firma
    ({}, "MIEMBRO", False, 404),                                              # no es de su comité
    ({}, "EMPRESA", True, 403),                                               # la empresa usa su portal
])
def test_descarga_restringida(acta, usuario, visible, codigo):
    usuarios = {"COORDINADOR": COORDINADOR, "MIEMBRO": MIEMBRO, "EMPRESA": EMPRESA}
    fila = _acta(**acta) if acta is not None else None
    app, cliente = _cliente(usuarios[usuario], Sesion(acta=fila, visible=visible))
    try:
        respuesta = cliente.get(f"/comite/actas/{uuid4()}/pdf")
    finally:
        app.dependency_overrides.clear()
    assert respuesta.status_code == codigo
