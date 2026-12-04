"""
Comité de cada expediente y de cada apelación (03/12/2026).

"El coordinador solo puede ver los documentos y el expediente que hizo el
auditor, elegir a los miembros del comité y asignar al líder; solo el líder
del comité puede firmar y decir si se otorgó o no la certificación (firma en
los dos casos). Cada expediente puede tener un comité y un líder diferente."
Igual en las apelaciones. Bases falsas: nunca toca la base real.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from core.database import get_db
from core.security import get_current_user
from modules.apelaciones.apelaciones_service import ApelacionesService
from modules.comite import comite_expediente, lider_expediente

COORDINADOR = {"id_usuario": str(uuid4()), "nombre": "Coordinación", "role_name": "Coordinador"}
LIDER = {"id_usuario": str(uuid4()), "nombre": "Lina Líder", "role_name": "Comité"}
MIEMBRO = {"id_usuario": str(uuid4()), "nombre": "Mario Miembro", "role_name": "Comité"}
AJENO = {"id_usuario": str(uuid4()), "nombre": "Andrés Ajeno", "role_name": "Comité"}


def _resultado(filas=None, escalar=None):
    resultado = MagicMock()
    filas = filas or []
    resultado.mappings.return_value.first.return_value = filas[0] if filas else None
    resultado.mappings.return_value.all.return_value = filas
    resultado.scalar.return_value = escalar
    return resultado


class Base:
    """Responde según el texto del SQL: comité, líder y elegibles del expediente."""

    def __init__(self, *, miembros=(), lider=None, estado="En revision", elegibles=None, impedidos=()):
        self.miembros = {str(m["id_usuario"]) for m in miembros}
        self.lider = lider
        self.estado = estado
        self.elegibles = elegibles if elegibles is not None else [LIDER, MIEMBRO, AJENO]
        self.impedidos = set(impedidos)
        self.sql: list[str] = []
        self.params: list = []
        self.commits = 0

    async def execute(self, consulta, params=None):
        sql = str(consulta)
        self.sql.append(sql)
        self.params.append(params or {})
        params = params or {}
        if "AS miembro" in sql:
            return _resultado([{"miembro": params.get("m_usuario") in self.miembros}])
        if "AS visible" in sql:
            return _resultado([{"visible": params.get("pv_usuario") in self.miembros}])
        if "AS disponible" in sql:
            return _resultado([{"disponible": True}])
        if "pg_advisory" in sql:
            return _resultado()
        if "FROM asignacion_lider_comite a" in sql and "FOR UPDATE" in sql and "por_expediente" not in sql:
            return _resultado([])
        if "FROM asignacion_lider_comite a" in sql:
            return _resultado([{"id_asignacion": uuid4(), "id_usuario": self.lider["id_usuario"],
                                "nombre": self.lider["nombre"], "correo": "l@x.co", "fecha_inicio": None,
                                "por_expediente": True}] if self.lider else [])
        if "FROM solicitud s" in sql:
            return _resultado([{"id_solicitud": uuid4(), "estado": self.estado, "codigo": "SOL-1"}])
        if "AS impedimento" in sql and "FROM usuario u" in sql:
            return _resultado([{"id_usuario": e["id_usuario"], "nombre": e["nombre"], "correo": "x@x.co",
                                "impedimento": "solicitud" if e["id_usuario"] in self.impedidos else None}
                               for e in self.elegibles])
        if "FROM comite_expediente_miembro cem" in sql:
            return _resultado([{"id_usuario": e["id_usuario"], "nombre": e["nombre"], "correo": "x@x.co",
                                "estado": "Activo", "fecha_inicio": None}
                               for e in self.elegibles if e["id_usuario"] in self.miembros])
        return _resultado()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    def hubo(self, texto):
        return any(texto in s for s in self.sql)


def _permiso(db, accion, usuario):
    return asyncio.run(comite_expediente.exigir_permiso_accion(db, uuid4(), accion, usuario))


# ---------------------------------------------------------------- quién hace qué

@pytest.mark.parametrize("accion", ["aprobar", "rechazar", "decisiones", "decision-definitiva",
                                    "decision-borrador", "comentarios-debate", "cerrar-expediente"])
def test_el_coordinador_solo_consulta_no_decide_ni_evalua(accion):
    with pytest.raises(HTTPException) as error:
        _permiso(Base(miembros=[LIDER], lider=LIDER), accion, COORDINADOR)
    assert error.value.status_code == 403
    assert "Coordinador solo consulta" in error.value.detail


def test_el_coordinador_puede_reabrir_el_dictamen():
    _permiso(Base(), "reabrir-dictamen", COORDINADOR)


@pytest.mark.parametrize("accion", ["aprobar", "rechazar", "decisiones", "decision-definitiva", "cerrar-expediente"])
def test_solo_el_lider_decide_si_se_otorga_la_certificacion(accion):
    db = Base(miembros=[LIDER, MIEMBRO], lider=LIDER)
    _permiso(db, accion, LIDER)
    with pytest.raises(HTTPException) as error:
        _permiso(db, accion, MIEMBRO)
    assert error.value.status_code == 403
    assert "Lina Líder" in error.value.detail


def test_sin_lider_asignado_nadie_decide():
    with pytest.raises(HTTPException) as error:
        _permiso(Base(miembros=[MIEMBRO]), "aprobar", MIEMBRO)
    assert error.value.status_code == 409
    assert "líder" in error.value.detail


@pytest.mark.parametrize("accion", ["decision-borrador", "comentarios-debate", "observaciones-acta",
                                    "restricciones-alcance", "solicitar-info-adicional"])
def test_los_miembros_del_comite_evaluan_y_los_ajenos_no(accion):
    db = Base(miembros=[LIDER, MIEMBRO], lider=LIDER)
    _permiso(db, accion, MIEMBRO)
    _permiso(db, accion, LIDER)
    with pytest.raises(HTTPException) as error:
        _permiso(db, accion, AJENO)
    assert error.value.status_code == 403


def test_el_ajeno_al_comite_no_ve_el_expediente_404():
    from modules.comite.imparcialidad import MENSAJE_NO_ENCONTRADO, exigir_imparcialidad

    db = Base(miembros=[LIDER])

    async def _impedimento_ninguno(consulta, params=None):
        if "AS impedimento" in str(consulta) and "FROM usuario u" not in str(consulta):
            return _resultado([{"impedimento": None}])
        return await Base.execute(db, consulta, params)

    db.execute = _impedimento_ninguno
    with pytest.raises(HTTPException) as error:
        asyncio.run(exigir_imparcialidad(db, uuid4(), AJENO))
    assert error.value.status_code == 404 and error.value.detail == MENSAJE_NO_ENCONTRADO
    asyncio.run(exigir_imparcialidad(db, uuid4(), LIDER))
    asyncio.run(exigir_imparcialidad(db, uuid4(), COORDINADOR))


# ---------------------------------------------------------------- el Coordinador arma el comité

def test_el_coordinador_arma_el_comite_y_elige_el_lider():
    db = Base()
    respuesta = asyncio.run(comite_expediente.asignar(
        db, uuid4(), [LIDER["id_usuario"], MIEMBRO["id_usuario"]], LIDER["id_usuario"], COORDINADOR
    ))
    inserts = [p for s, p in zip(db.sql, db.params) if "INSERT INTO comite_expediente_miembro" in s]
    assert {p["id_usuario"] for p in inserts} == {LIDER["id_usuario"], MIEMBRO["id_usuario"]}
    lider = next(p for s, p in zip(db.sql, db.params) if "INSERT INTO asignacion_lider_comite" in s)
    assert lider["id_usuario"] == LIDER["id_usuario"] and lider["id_solicitud"]
    assert db.hubo("UPDATE comite_expediente_miembro SET fecha_fin")  # quien sale del comité
    assert respuesta["lider"]["nombre"] == "Lina Líder"
    assert db.commits == 1


@pytest.mark.parametrize(("miembros", "lider", "codigo"), [
    ([], None, 422),
    (["MIEMBRO"], "LIDER", 422),           # el líder debe ser miembro
    (["LIDER"], "no-es-uuid", 422),
])
def test_validaciones_del_comite(miembros, lider, codigo):
    ids = {"LIDER": LIDER["id_usuario"], "MIEMBRO": MIEMBRO["id_usuario"]}
    db = Base()
    with pytest.raises(HTTPException) as error:
        asyncio.run(comite_expediente.asignar(
            db, uuid4(), [ids[m] for m in miembros], ids.get(lider, lider), COORDINADOR
        ))
    assert error.value.status_code == codigo
    assert db.commits == 0


def test_no_se_elige_a_un_impedido():
    db = Base(impedidos={MIEMBRO["id_usuario"]})
    with pytest.raises(HTTPException) as error:
        asyncio.run(comite_expediente.asignar(
            db, uuid4(), [LIDER["id_usuario"], MIEMBRO["id_usuario"]], LIDER["id_usuario"], COORDINADOR
        ))
    assert error.value.status_code == 409 and "Mario Miembro" in error.value.detail
    assert not db.hubo("INSERT INTO comite_expediente_miembro")


def test_con_dictamen_el_comite_queda_fijo():
    db = Base(estado="Aprobada", miembros=[LIDER], lider=LIDER)
    with pytest.raises(HTTPException) as error:
        asyncio.run(comite_expediente.asignar(db, uuid4(), [MIEMBRO["id_usuario"]], MIEMBRO["id_usuario"], COORDINADOR))
    assert error.value.status_code == 409 and "reabra el dictamen" in error.value.detail


def test_cada_expediente_tiene_su_propio_lider():
    """La asignación del líder va atada al id_solicitud del expediente."""
    db = Base()
    uno, dos = uuid4(), uuid4()
    asyncio.run(comite_expediente.asignar(db, uno, [LIDER["id_usuario"]], LIDER["id_usuario"], COORDINADOR))
    asyncio.run(comite_expediente.asignar(db, dos, [MIEMBRO["id_usuario"]], MIEMBRO["id_usuario"], COORDINADOR))
    lideres = [p for s, p in zip(db.sql, db.params) if "INSERT INTO asignacion_lider_comite" in s]
    assert [(p["id_solicitud"], p["id_usuario"]) for p in lideres] == [
        (str(uno), LIDER["id_usuario"]), (str(dos), MIEMBRO["id_usuario"]),
    ]


# ---------------------------------------------------------------- rutas

def _cliente(usuario, sesion):
    from main import app

    async def _db():
        yield sesion

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: usuario
    return app, TestClient(app)


def test_rutas_del_comite_del_expediente_solo_para_el_coordinador():
    cuerpo = {"expediente_id": str(uuid4()), "miembros": [LIDER["id_usuario"]], "id_lider": LIDER["id_usuario"]}
    app, cliente = _cliente(COORDINADOR, Base())
    try:
        assert cliente.get(f"/comite/comite-expediente/{uuid4()}").status_code == 200
        assert cliente.put("/comite/comite-expediente", json=cuerpo).status_code == 200
    finally:
        app.dependency_overrides.clear()
    app, cliente = _cliente(LIDER, Base())
    try:
        assert cliente.get(f"/comite/comite-expediente/{uuid4()}").status_code == 403
        assert cliente.put("/comite/comite-expediente", json=cuerpo).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("ruta", ["/comite/aprobar", "/comite/rechazar", "/comite/decisiones",
                                  "/comite/decision-definitiva", "/comite/acta-definitiva", "/comite/firmar-acta"])
def test_el_coordinador_no_aprueba_rechaza_ni_firma(ruta):
    app, cliente = _cliente(COORDINADOR, Base())
    try:
        respuesta = cliente.post(ruta, json={"expediente_id": str(uuid4()), "comentario": "x", "password_firma": "x"})
    finally:
        app.dependency_overrides.clear()
    assert respuesta.status_code == 403


# ---------------------------------------------------------------- apelaciones

ID_APELACION = uuid4()


def test_asignar_comite_de_apelacion_exige_el_lider_entre_los_miembros():
    servicio = ApelacionesService(AsyncMock())
    miembro, otro = uuid4(), uuid4()
    with pytest.raises(ValueError, match="líder"):
        asyncio.run(servicio.assign_committee(ID_APELACION, [miembro]))
    with pytest.raises(ValueError, match="miembros"):
        asyncio.run(servicio.assign_committee(ID_APELACION, [miembro], id_lider=otro))


def _servicio_con_lider(lider):
    servicio = ApelacionesService(AsyncMock())
    servicio.lider_de_apelacion = AsyncMock(return_value=lider)
    return servicio


def test_solo_el_lider_decide_la_apelacion():
    lider = {"id_usuario": LIDER["id_usuario"], "nombre": "Lina Líder", "correo": "l@x.co"}
    asyncio.run(_servicio_con_lider(lider).exigir_lider(ID_APELACION, LIDER))
    for usuario, codigo in ((MIEMBRO, 403), (COORDINADOR, 403)):
        with pytest.raises(HTTPException) as error:
            asyncio.run(_servicio_con_lider(lider).exigir_lider(ID_APELACION, usuario))
        assert error.value.status_code == codigo
    with pytest.raises(HTTPException) as error:
        asyncio.run(_servicio_con_lider(None).exigir_lider(ID_APELACION, LIDER))
    assert error.value.status_code == 409


@pytest.mark.parametrize("decision", ["APROBADA", "RECHAZADA"])
def test_la_decision_de_la_apelacion_se_firma_en_los_dos_casos(monkeypatch, decision):
    """Sin contraseña de firma no se decide: aprobada o no, el líder la firma."""
    servicio = _servicio_con_lider({"id_usuario": LIDER["id_usuario"], "nombre": "Lina", "correo": "l@x.co"})
    monkeypatch.setattr(ApelacionesService, "get_apelacion_by_id", AsyncMock(return_value={"id": ID_APELACION}))
    with pytest.raises(HTTPException) as error:
        asyncio.run(servicio.registrar_decision_final(ID_APELACION, decision, "fundamento", LIDER, None))
    assert error.value.status_code == 422 and "contraseña de firma" in error.value.detail
    servicio.db.execute.assert_not_awaited()


@pytest.mark.parametrize("ruta", ["resolve", "aprobar", "rechazar", "asignar-comite"])
def test_rutas_de_apelacion_que_el_coordinador_ya_no_usa_para_decidir(ruta):
    cuerpo = {"decision": "APROBADA", "password_firma": "x"} if ruta == "resolve" else {}
    if ruta == "asignar-comite":
        cuerpo = {"miembros_comite": [LIDER["id_usuario"]], "id_lider": LIDER["id_usuario"]}
    usuario = LIDER if ruta == "asignar-comite" else COORDINADOR
    app, cliente = _cliente(usuario, Base())
    try:
        respuesta = cliente.post(f"/api/apelaciones/{ID_APELACION}/{ruta}", json=cuerpo)
    finally:
        app.dependency_overrides.clear()
    assert respuesta.status_code == 403


def test_al_aprobar_la_apelacion_su_lider_firma_el_certificado(monkeypatch):
    """El líder de la apelación queda como líder del expediente (firma el certificado)."""
    fijar = AsyncMock(return_value={"cambio": True})
    monkeypatch.setattr(lider_expediente, "fijar", fijar)
    monkeypatch.setattr(lider_expediente, "modo_por_expediente", AsyncMock(return_value=True))
    servicio = _servicio_con_lider({"id_usuario": LIDER["id_usuario"], "nombre": "Lina", "correo": "l@x.co"})
    id_solicitud = uuid4()
    asyncio.run(servicio._lider_apelacion_firma_expediente(ID_APELACION, id_solicitud, COORDINADOR))
    assert fijar.await_args.args[1:3] == (id_solicitud, LIDER["id_usuario"])
    servicio.db.commit.assert_awaited()
