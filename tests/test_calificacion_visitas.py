"""Evaluación de visitas por cualquier auditor asignado (rol único "Auditor") y su consulta desde el Comité."""

import io
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import Workbook

from core import almacen_archivos
from core.database import get_db
from core.security import get_current_user
from modules.calificacion_visitas.calificacion_service import (
    MENSAJE_FALTA_SQL,
    MENSAJE_NO_ASIGNADO,
    CalificacionVisitaService,
    validar_calificacion,
)
from modules.calificacion_visitas import evaluacion_excel

AUDITOR = {"id_usuario": str(uuid4()), "nombre": "Ana Auditora", "role_name": "Auditor"}
COMITE = {"id_usuario": str(uuid4()), "nombre": "Carlos Comité", "role_name": "Comité"}
COORDINADOR = {"id_usuario": str(uuid4()), "nombre": "Coordinación", "role_name": "Coordinador"}
AUXILIAR = {"id_usuario": str(uuid4()), "nombre": "Aux", "role_name": "Auxiliar"}
EMPRESA = {"id_usuario": str(uuid4()), "nombre": "Empresa", "role_name": "Empresa"}

VALIDO = {"calificacion": 85, "comentario_visita": "La visita se desarrolló sin contratiempos."}


def _xlsx() -> bytes:
    libro = Workbook()
    libro.active["A1"] = "Requisito"
    salida = io.BytesIO()
    libro.save(salida)
    return salida.getvalue()


MATRIZ = ("matriz_evaluacion.xlsx", _xlsx())


@pytest.fixture(autouse=True)
def almacen_temporal(monkeypatch, tmp_path):
    """La matriz se escribe en un directorio temporal, nunca en storage/ del proyecto."""
    monkeypatch.setattr(almacen_archivos, "RAIZ_PROYECTO", tmp_path)
    return tmp_path


@pytest.fixture
def matriz_adjunta(monkeypatch):
    """Cada evaluación del expediente trae su matriz de evaluación adjunta."""
    async def _leer(db, id_programacion, id_auditor):
        return {"nombre_original": "matriz.xlsx", "tamano_bytes": 1024,
                "fecha_subida": "2026-11-30T10:00:00+00:00", "extension": ".xlsx"}

    monkeypatch.setattr(evaluacion_excel, "leer_metadatos", _leer)


def _resultado(filas=None):
    resultado = MagicMock()
    filas = filas or []
    resultado.mappings.return_value.first.return_value = filas[0] if filas else None
    resultado.mappings.return_value.all.return_value = filas
    return resultado


class BaseFalsa:
    """Responde según la consulta que llega (solo lo que usa el servicio)."""

    def __init__(self, *, tabla=True, visita=None, solicitud=None, visitas=None, impedimento=None, asignaciones=None,
                 ya_calificada=False):
        self.tabla = tabla
        # El auditor ya guardó su evaluación de la visita (es definitiva).
        self.ya_calificada = ya_calificada
        self.visita = visita
        self.solicitud = solicitud
        self.visitas = visitas or []
        self.impedimento = impedimento
        self.asignaciones = asignaciones or []
        self.sql: list[str] = []
        self.insert_params = None
        self.commit = AsyncMock()
        self.rollback = AsyncMock()

    async def execute(self, consulta, params=None):
        sql = str(consulta)
        self.sql.append(sql)
        if "AS evaluaciones" in sql:
            return _resultado(self.visitas)
        if "AS impedimento" in sql:
            return _resultado([{"impedimento": self.impedimento}])
        if "AS visible" in sql:
            # COMITE hace parte del comité del expediente (comite_expediente.py).
            return _resultado([{"visible": True}])
        if "to_regclass" in sql:
            return _resultado([{"existe": self.tabla}])
        if "FROM programacion_visita p" in sql and "asignado" in sql:
            return _resultado([self.visita] if self.visita else [])
        if "FROM solicitud" in sql and "FOR UPDATE" in sql:
            return _resultado([self.solicitud] if self.solicitud else [])
        if "SELECT estado FROM programacion_visita WHERE id_programacion = :id" in sql:
            return _resultado([])  # sin visita: la ruta sigue al registro y responde 404/503
        if "INSERT INTO calificacion_visita" in sql:
            self.insert_params = params
            if self.ya_calificada:
                return _resultado([])  # ON CONFLICT DO NOTHING
            return _resultado([{
                "id_calificacion": uuid4(), "id_programacion": params["id_programacion"],
                "id_solicitud": params["id_solicitud"], "calificacion": params["calificacion"],
                "comentario_visita": params["comentario_visita"],
                "situaciones_encontradas": params["situaciones_encontradas"],
                "oportunidades_mejora": params["oportunidades_mejora"],
                "fecha_registro": datetime.now(), "fecha_actualizacion": None, "creada": True,
            }])
        if "SELECT id_solicitud, estado FROM solicitud" in sql:
            return _resultado([self.solicitud] if self.solicitud else [])
        if "WHERE c.id_auditor" in sql:
            return _resultado([])
        if "FROM detalle_programacion_auditor" in sql and "WHERE id_usuario = :id_auditor" in sql:
            return _resultado(self.asignaciones)
        raise AssertionError(f"Consulta inesperada: {sql[:120]}")


def _visita(**cambios):
    visita = {
        "id_programacion": uuid4(), "id_solicitud": uuid4(), "estado": "Confirmada",
        "fecha_inicio": datetime.now() - timedelta(hours=2), "asignado": True,
    }
    visita.update(cambios)
    return visita


# ---------------------------------------------------------------- validación

@pytest.mark.parametrize("valor", [0, 101, -5, 50.5, "abc", None, True, "", "12.3"])
def test_calificacion_fuera_de_rango_o_no_entera_se_rechaza(valor):
    with pytest.raises(HTTPException) as error:
        validar_calificacion({**VALIDO, "calificacion": valor})
    assert error.value.status_code == 422


@pytest.mark.parametrize("valor, esperado", [(1, 1), (100, 100), ("75", 75), (60.0, 60)])
def test_calificacion_valida_de_1_a_100(valor, esperado):
    assert validar_calificacion({**VALIDO, "calificacion": valor})["calificacion"] == esperado


def test_sin_ningun_comentario_se_rechaza():
    with pytest.raises(HTTPException) as error:
        validar_calificacion({"calificacion": 80, "comentario_visita": "   ", "situaciones_encontradas": ""})
    assert error.value.status_code == 422
    assert "al menos un comentario" in error.value.detail


def test_comentario_corto_o_muy_largo_se_rechaza():
    with pytest.raises(HTTPException) as corto:
        validar_calificacion({"calificacion": 80, "oportunidades_mejora": "corto"})
    assert "al menos 10" in corto.value.detail
    with pytest.raises(HTTPException) as largo:
        validar_calificacion({"calificacion": 80, "situaciones_encontradas": "x" * 2001})
    assert "2000" in largo.value.detail


def test_basta_un_comentario_y_los_vacios_quedan_en_null():
    limpio = validar_calificacion({"calificacion": 90, "situaciones_encontradas": "  Se encontró un extintor vencido.  "})
    assert limpio == {
        "calificacion": 90,
        "comentario_visita": None,
        "situaciones_encontradas": "Se encontró un extintor vencido.",
        "oportunidades_mejora": None,
    }


# ---------------------------------------------------------------- guardar (cualquier auditor asignado)

@pytest.mark.asyncio
async def test_auditor_asignado_califica_la_visita():
    visita = _visita()
    db = BaseFalsa(visita=visita, solicitud={"estado": "En revision"})
    respuesta = await CalificacionVisitaService(db).guardar(visita["id_programacion"], VALIDO, AUDITOR, *MATRIZ)
    assert respuesta["mensaje"] == "Evaluación guardada de forma definitiva."
    assert respuesta["calificacion"]["excel"]["nombre"] == "matriz_evaluacion.xlsx"
    assert db.insert_params["id_auditor"] == AUDITOR["id_usuario"]
    assert db.insert_params["id_solicitud"] == str(visita["id_solicitud"])
    assert db.insert_params["calificacion"] == 85
    # Definitiva: nunca se reemplaza una evaluación ya guardada.
    assert any("ON CONFLICT (id_programacion, id_auditor) DO NOTHING" in s for s in db.sql)
    assert not any("DO UPDATE" in s for s in db.sql)
    assert db.commit.await_count == 1
    # Ya no se mira el rol (antes solo el líder): basta estar asignado.
    assert not any("lider" in s.lower() or "es_lider" in s for s in db.sql)


@pytest.mark.asyncio
async def test_cualquier_integrante_del_equipo_califica():
    """Un integrante que antes era 'Observador' ahora evalúa igual que el resto."""
    visita = _visita(rol_auditor="Observador")
    db = BaseFalsa(visita=visita, solicitud={"estado": "En revision"})
    respuesta = await CalificacionVisitaService(db).guardar(visita["id_programacion"], VALIDO, AUDITOR, *MATRIZ)
    assert respuesta["calificacion"]["calificacion"] == 85
    assert db.insert_params is not None


@pytest.mark.asyncio
async def test_calificar_sin_matriz_responde_422_y_no_guarda(almacen_temporal):
    visita = _visita()
    db = BaseFalsa(visita=visita, solicitud={"estado": "En revision"})
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).guardar(visita["id_programacion"], VALIDO, AUDITOR)
    assert error.value.status_code == 422
    assert "matriz de evaluación" in error.value.detail
    assert db.commit.await_count == 0 and db.rollback.await_count == 1


@pytest.mark.asyncio
async def test_la_evaluacion_guardada_es_definitiva_y_no_se_edita(almacen_temporal):
    """03/12/2026: no hay borrador; después de guardar no se puede editar."""
    from modules.calificacion_visitas.calificacion_service import MENSAJE_DEFINITIVA

    visita = _visita()
    db = BaseFalsa(visita=visita, solicitud={"estado": "En revision"})
    await CalificacionVisitaService(db).guardar(visita["id_programacion"], VALIDO, AUDITOR, *MATRIZ)
    carpeta = almacen_temporal / evaluacion_excel.CARPETA / str(visita["id_programacion"])
    assert (carpeta / f"{AUDITOR['id_usuario']}.xlsx").read_bytes() == MATRIZ[1]

    # Intentar cambiarla (con o sin matriz nueva) responde 409 y no toca nada.
    for archivo in ((), MATRIZ):
        db = BaseFalsa(visita=visita, solicitud={"estado": "En revision"}, ya_calificada=True)
        with pytest.raises(HTTPException) as error:
            await CalificacionVisitaService(db).guardar(
                visita["id_programacion"], {**VALIDO, "calificacion": 60}, AUDITOR, *archivo
            )
        assert error.value.status_code == 409 and error.value.detail == MENSAJE_DEFINITIVA
        db.commit.assert_not_awaited()
    assert (carpeta / f"{AUDITOR['id_usuario']}.xlsx").read_bytes() == MATRIZ[1]


@pytest.mark.asyncio
async def test_un_archivo_que_no_es_excel_se_rechaza_al_calificar():
    visita = _visita()
    db = BaseFalsa(visita=visita, solicitud={"estado": "En revision"})
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).guardar(visita["id_programacion"], VALIDO, AUDITOR, "matriz.pdf", b"%PDF-1.4")
    assert error.value.status_code == 422
    assert db.insert_params is None


@pytest.mark.asyncio
async def test_mis_calificaciones_lista_todas_las_visitas_asignadas():
    lider, observador = uuid4(), uuid4()
    db = BaseFalsa(asignaciones=[{"id_programacion": lider}, {"id_programacion": observador}])
    respuesta = await CalificacionVisitaService(db).mis_calificaciones(AUDITOR)
    assert respuesta["visitas_asignadas"] == sorted([str(lider), str(observador)])
    # Clave vieja conservada por compatibilidad.
    assert respuesta["visitas_lider"] == respuesta["visitas_asignadas"]


@pytest.mark.asyncio
async def test_auditor_no_asignado_no_puede_calificar():
    visita = _visita(asignado=False)
    db = BaseFalsa(visita=visita, solicitud={"estado": "En revision"})
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).guardar(visita["id_programacion"], VALIDO, AUDITOR)
    assert error.value.status_code == 403
    assert error.value.detail == MENSAJE_NO_ASIGNADO
    assert db.insert_params is None


@pytest.mark.asyncio
@pytest.mark.parametrize("usuario", [COMITE, COORDINADOR, AUXILIAR, EMPRESA])
async def test_solo_el_rol_auditor_califica(usuario):
    db = BaseFalsa(visita=_visita(), solicitud={"estado": "En revision"})
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).guardar(uuid4(), VALIDO, usuario)
    assert error.value.status_code == 403
    assert db.sql == []


@pytest.mark.asyncio
async def test_visita_cancelada_no_se_califica():
    visita = _visita(estado="Cancelada")
    db = BaseFalsa(visita=visita, solicitud={"estado": "En revision"})
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).guardar(visita["id_programacion"], VALIDO, AUDITOR)
    assert error.value.status_code == 409
    assert "cancelada" in error.value.detail


@pytest.mark.asyncio
async def test_visita_que_no_ha_empezado_no_se_califica_pero_finalizada_si():
    futura = _visita(estado="Programada", fecha_inicio=datetime.now() + timedelta(days=3))
    db = BaseFalsa(visita=futura, solicitud={"estado": "En revision"})
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).guardar(futura["id_programacion"], VALIDO, AUDITOR)
    assert error.value.status_code == 409
    assert "no ha empezado" in error.value.detail

    finalizada = _visita(estado="Finalizada", fecha_inicio=datetime.now() + timedelta(days=3))
    db = BaseFalsa(visita=finalizada, solicitud={"estado": "En revision"})
    respuesta = await CalificacionVisitaService(db).guardar(finalizada["id_programacion"], VALIDO, AUDITOR, *MATRIZ)
    assert respuesta["calificacion"]["calificacion"] == 85


@pytest.mark.asyncio
@pytest.mark.parametrize("estado", ["Aprobada", "APROBADO", "Rechazada", "Cerrada"])
async def test_tras_la_decision_del_comite_queda_bloqueada(estado):
    visita = _visita()
    db = BaseFalsa(visita=visita, solicitud={"estado": estado})
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).guardar(visita["id_programacion"], VALIDO, AUDITOR)
    assert error.value.status_code == 409
    assert db.insert_params is None
    # La solicitud se bloquea igual que cuando el Comité decide.
    assert any("FOR UPDATE" in s for s in db.sql)


@pytest.mark.asyncio
async def test_visita_inexistente_da_404():
    db = BaseFalsa(visita=None)
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).guardar(uuid4(), VALIDO, AUDITOR)
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_sin_la_tabla_responde_503_claro():
    db = BaseFalsa(tabla=False, visita=_visita(), solicitud={"estado": "En revision"})
    for llamada in (
        CalificacionVisitaService(db).guardar(uuid4(), VALIDO, AUDITOR),
        CalificacionVisitaService(db).mis_calificaciones(AUDITOR),
        CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COMITE),
    ):
        with pytest.raises(HTTPException) as error:
            await llamada
        assert error.value.status_code == 503
        assert error.value.detail == MENSAJE_FALTA_SQL


# ---------------------------------------------------------------- comité

def _evaluacion(nota, nombre="Ana"):
    return {
        "id_auditor": str(uuid4()), "nombre": nombre, "rol": "Auditor", "calificacion": nota,
        "comentario_visita": "Bien en general.", "situaciones_encontradas": None,
        "oportunidades_mejora": None, "fecha_registro": "2026-11-11T10:00:00", "fecha_actualizacion": None,
    }


def _visita_eval(dia, *notas, auditores=1, como_texto=False):
    import json

    evaluaciones = [_evaluacion(n, f"Auditor {i}") for i, n in enumerate(notas, start=1)]
    return {
        "id_programacion": uuid4(), "fecha_inicio": datetime(2026, 11, dia, 8), "fecha_fin": None,
        "estado_visita": "Finalizada", "auditores_asignados": auditores,
        # asyncpg puede devolver el json como texto: el servicio lo convierte.
        "evaluaciones": json.dumps(evaluaciones) if como_texto else evaluaciones,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("usuario", [COMITE, COORDINADOR])
async def test_comite_y_coordinador_ven_las_evaluaciones_por_visita(usuario, matriz_adjunta):
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"},
                   visitas=[_visita_eval(10, 91), _visita_eval(12, 70)])
    respuesta = await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), usuario)
    assert respuesta["total_visitas"] == 2
    assert respuesta["calificadas"] == 2
    assert respuesta["promedio"] == 80.5          # varias visitas: hay promedio
    assert respuesta["faltantes"] == [] and respuesta["puede_decidir"] is True
    assert respuesta["bloqueada"] is False
    # Solo cuentan evaluaciones de auditores asignados a la visita, sin mirar el rol.
    sql = next(s for s in db.sql if "AS evaluaciones" in s)
    assert "detalle_programacion_auditor" in sql and "lider" not in sql.lower()


@pytest.mark.asyncio
async def test_varias_evaluaciones_de_la_misma_visita_se_muestran_todas_con_su_promedio(matriz_adjunta):
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"},
                   visitas=[_visita_eval(10, 90, 75, 80, auditores=3, como_texto=True)])
    respuesta = await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COMITE)
    visita = respuesta["visitas"][0]
    assert [e["calificacion"] for e in visita["evaluaciones"]] == [90, 75, 80]
    assert visita["total_evaluaciones"] == 3
    assert visita["calificacion"] == 81.7          # promedio de la visita
    assert respuesta["puede_decidir"] is True
    assert respuesta["promedio"] is None           # una sola visita: sin promedio del expediente


@pytest.mark.asyncio
async def test_con_una_sola_visita_no_hay_promedio():
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"}, visitas=[_visita_eval(10, 88)])
    respuesta = await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COMITE)
    assert respuesta["promedio"] is None and respuesta["calificadas"] == 1


@pytest.mark.asyncio
async def test_faltantes_explican_que_visita_falta(matriz_adjunta):
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"},
                   visitas=[_visita_eval(10, 90), _visita_eval(12, auditores=2), _visita_eval(14, auditores=0)])
    respuesta = await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COMITE)
    assert respuesta["puede_decidir"] is False
    textos = [f["texto"] for f in respuesta["faltantes"]]
    assert textos == [
        "falta la evaluación de la visita 2 del 12/11/2026",
        "la visita 3 del 14/11/2026 no tiene auditores asignados que puedan evaluarla",
    ]


@pytest.mark.asyncio
async def test_sin_visitas_no_hay_nada_que_exigir():
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"}, visitas=[])
    respuesta = await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COMITE)
    assert respuesta["promedio"] is None and respuesta["visitas"] == [] and respuesta["puede_decidir"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("usuario", [AUDITOR, AUXILIAR, EMPRESA])
async def test_otros_roles_no_leen_las_calificaciones_del_expediente(usuario):
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"}, visitas=[_visita_eval(10, 90)])
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), usuario)
    assert error.value.status_code == 403
    assert db.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("motivo", ["solicitud", "apelacion"])
async def test_miembro_del_comite_impedido_no_lee_las_calificaciones(motivo):
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"},
                   visitas=[_visita_eval(10, 90)], impedimento=motivo)
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COMITE)
    # 404: al impedido no se le revela que el expediente existe.
    assert error.value.status_code == 404
    # No llegó a consultar las calificaciones.
    assert not any("AS evaluaciones" in s for s in db.sql)


@pytest.mark.asyncio
async def test_el_coordinador_no_pasa_por_la_regla_de_imparcialidad():
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"},
                   visitas=[_visita_eval(10, 90)], impedimento="solicitud")
    respuesta = await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COORDINADOR)
    assert respuesta["calificadas"] == 1
    assert not any("AS impedimento" in s for s in db.sql)


@pytest.mark.asyncio
async def test_expediente_inexistente_da_404():
    db = BaseFalsa(solicitud=None)
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COMITE)
    assert error.value.status_code == 404


# ---------------------------------------------------------------- bloqueo de la decisión

@pytest.mark.asyncio
async def test_decision_bloqueada_si_falta_la_evaluacion_de_una_visita():
    db = BaseFalsa(visitas=[_visita_eval(10, 90), _visita_eval(12, auditores=2)])
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).exigir_calificaciones_para_decidir(uuid4())
    assert error.value.status_code == 409
    assert "falta la evaluación de la visita 2" in error.value.detail
    assert "auditor asignado a la visita" in error.value.detail
    assert "líder" not in error.value.detail


@pytest.mark.asyncio
async def test_decision_permitida_con_al_menos_una_evaluacion_por_visita(matriz_adjunta):
    # La visita 2 tiene 3 auditores pero basta con que uno la evalúe.
    db = BaseFalsa(visitas=[_visita_eval(10, 90), _visita_eval(12, 75, auditores=3)])
    await CalificacionVisitaService(db).exigir_calificaciones_para_decidir(uuid4())


@pytest.mark.asyncio
async def test_decision_bloqueada_si_la_evaluacion_no_tiene_matriz():
    db = BaseFalsa(visitas=[_visita_eval(10, 90)])
    with pytest.raises(HTTPException) as error:
        await CalificacionVisitaService(db).exigir_calificaciones_para_decidir(uuid4())
    assert error.value.status_code == 409
    assert "falta la matriz de evaluación (Excel) de la visita 1" in error.value.detail


@pytest.mark.asyncio
async def test_el_comite_ve_que_falta_la_matriz():
    db = BaseFalsa(solicitud={"id_solicitud": uuid4(), "estado": "En revision"}, visitas=[_visita_eval(10, 90)])
    respuesta = await CalificacionVisitaService(db).calificaciones_expediente(uuid4(), COMITE)
    assert respuesta["puede_decidir"] is False
    assert respuesta["faltantes"][0]["motivo"] == "sin_matriz"
    assert respuesta["visitas"][0]["evaluaciones"][0]["excel"] is None


@pytest.mark.asyncio
async def test_sin_la_tabla_la_decision_no_se_bloquea():
    db = BaseFalsa(tabla=False, visitas=[_visita_eval(12)])
    estado = await CalificacionVisitaService(db).estado_para_decidir(uuid4())
    assert estado == {"activa": False, "faltantes": [], "puede_decidir": True}
    await CalificacionVisitaService(db).exigir_calificaciones_para_decidir(uuid4())
    assert not any("AS evaluaciones" in s for s in db.sql)


# ---------------------------------------------------------------- rutas

def test_rutas_registradas_y_503_por_http():
    from main import app

    rutas = app.openapi()["paths"]
    assert "put" in rutas["/calificacion-visitas/programacion/{id_programacion}"]
    assert "get" in rutas["/calificacion-visitas/expediente/{id_solicitud}"]
    assert "get" in rutas["/calificacion-visitas/mias"]

    db = BaseFalsa(tabla=False)

    async def _db():
        yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: AUDITOR
    try:
        cliente = TestClient(app)
        respuesta = cliente.put(f"/calificacion-visitas/programacion/{uuid4()}", json=VALIDO)
        assert respuesta.status_code == 503
        assert respuesta.json()["detail"] == MENSAJE_FALTA_SQL
        respuesta = cliente.put(f"/calificacion-visitas/programacion/{uuid4()}", json={"calificacion": 150})
        assert respuesta.status_code == 422
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
