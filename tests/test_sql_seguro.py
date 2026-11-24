"""
Inyección SQL (24/11/2026): los UPDATE que arman la lista de columnas solo
aceptan columnas de una lista blanca fija, y las búsquedas LIKE escapan los
comodines del usuario. Los valores siempre van como parámetros enlazados.
"""

import pytest
from fastapi import HTTPException

from core.sql_seguro import asignaciones_set, escapar_like
from modules.solicitudes.sede_service import COLUMNAS_SEDE_EDITABLES
from modules.solicitudes.solicitud_schema import SolicitudEditar


def test_asignaciones_set_con_columnas_permitidas():
    sql = asignaciones_set({"observaciones": "x", "numero_sedes": 2}, SolicitudEditar.model_fields)
    assert sql == "observaciones = :observaciones, numero_sedes = :numero_sedes"


@pytest.mark.parametrize("clave", [
    "estado = 'Aprobada', observaciones",
    "observaciones; DROP TABLE solicitud--",
    "estado",
    "id_empresa",
    "Observaciones",
])
def test_asignaciones_set_rechaza_claves_fuera_de_la_lista_blanca(clave):
    with pytest.raises(HTTPException) as error:
        asignaciones_set({clave: "x"}, frozenset(SolicitudEditar.model_fields) | {"Observaciones"})
    assert error.value.status_code == 400


def test_los_valores_no_entran_al_texto_sql():
    malicioso = "x'; DROP TABLE solicitud; --"
    sql = asignaciones_set({"observaciones": malicioso}, SolicitudEditar.model_fields)
    assert malicioso not in sql


def test_sede_solo_edita_sus_columnas():
    assert COLUMNAS_SEDE_EDITABLES == {"nombre_sede", "es_principal", "direccion"}


def test_escapar_like():
    assert escapar_like("50%_a\\b") == "50\\%\\_a\\\\b"
