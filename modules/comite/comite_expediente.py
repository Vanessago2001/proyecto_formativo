"""
Comité de cada expediente de certificación (03/12/2026).

Decisión: "el coordinador solo puede ver los documentos y el expediente que
hizo el auditor, elegir a los miembros del comité y asignar al líder del
comité; solo el líder del comité puede firmar y decir si se otorgó o no la
certificación, y firma en los dos casos. Para cada expediente se debe poder
elegir un comité diferente y un líder diferente."

Cómo queda:
  · El Coordinador arma el comité de CADA expediente: elige los miembros
    (usuarios activos con rol Comité que no estén impedidos) y, entre ellos,
    al líder. Se guarda en `comite_expediente_miembro`; el líder además en
    `asignacion_lider_comite.id_solicitud`, de donde lo leen el acta y los
    certificados (modules/comite/lider_expediente.py).
  · Solo los miembros de ese comité ven el expediente y participan en la
    evaluación (borrador, debate, observaciones, restricciones, solicitar
    información).
  · Solo el líder decide si se otorga o no la certificación (aprobar,
    rechazar, registrar la decisión definitiva), genera y firma el acta
    (aprobada o rechazada), firma el certificado y cierra el expediente.
  · El Coordinador ya no decide ni firma: consulta el expediente y los
    documentos del auditor y arma el comité. Conserva "Reabrir dictamen";
    al reabrir, el comité de esa ronda termina y se arma uno nuevo.
  · Con dictamen vigente el comité no se cambia (el líder que decidió es el
    que firma); solo si el líder dejó de estar activo se puede elegir otro.

Compatibilidad: quien registró acciones sobre un expediente antes de que
existiera el comité por expediente lo sigue viendo (historial).
"""

from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.security import _normalize_role_name
from modules.comite import lider_expediente
from modules.comite.imparcialidad import MENSAJES as MENSAJES_IMPARCIALIDAD
from modules.comite.imparcialidad import sql_impedimento
from modules.solicitudes import estado_solicitud as estados

# Acciones que solo puede registrar el líder del comité del expediente.
ACCIONES_SOLO_LIDER = {"aprobar", "rechazar", "decisiones", "decision-definitiva", "cerrar-expediente"}
# Acciones del Coordinador (no son evaluar ni decidir).
ACCIONES_DEL_COORDINADOR = {"reabrir-dictamen"}

MENSAJE_SOLO_CONSULTA = (
    "El Coordinador solo consulta el expediente y arma su comité: "
    "la decisión y las firmas son del líder del comité."
)


def _id(usuario: dict | None) -> str:
    return str((usuario or {}).get("id_usuario") or (usuario or {}).get("id") or "")


def sql_es_miembro(columna_solicitud: str, expresion_usuario: str) -> str:
    """EXISTS: el usuario (expresión de texto) es miembro vigente del comité del expediente."""
    return f"""EXISTS (
        SELECT 1 FROM comite_expediente_miembro cem
        WHERE cem.id_solicitud = {columna_solicitud}
          AND cem.fecha_fin IS NULL
          AND cem.id_usuario::TEXT = {expresion_usuario}
    )"""


def sql_puede_ver(columna_solicitud: str, expresion_usuario: str) -> str:
    """
    El miembro del Comité ve el expediente si hace parte de su comité o si
    ya había registrado acciones en él (expedientes anteriores a este cambio).
    """
    return f"""({sql_es_miembro(columna_solicitud, expresion_usuario)}
        OR EXISTS (
            SELECT 1 FROM comite_accion cpv
            WHERE cpv.id_solicitud = {columna_solicitud}
              AND cpv.id_usuario = {expresion_usuario}
        ))"""


async def puede_ver(db: AsyncSession, id_solicitud, usuario: dict | None) -> bool:
    id_usuario = _id(usuario)
    if not id_usuario:
        return False
    resultado = await db.execute(
        text(f"SELECT {sql_puede_ver('CAST(:pv_solicitud AS UUID)', ':pv_usuario')} AS visible;"),
        {"pv_solicitud": str(id_solicitud), "pv_usuario": id_usuario},
    )
    fila = resultado.mappings().first()
    return bool(fila and fila.get("visible"))


async def es_miembro(db: AsyncSession, id_solicitud, usuario: dict | None) -> bool:
    id_usuario = _id(usuario)
    if not id_usuario:
        return False
    resultado = await db.execute(
        text(f"SELECT {sql_es_miembro('CAST(:m_solicitud AS UUID)', ':m_usuario')} AS miembro;"),
        {"m_solicitud": str(id_solicitud), "m_usuario": id_usuario},
    )
    fila = resultado.mappings().first()
    return bool(fila and fila.get("miembro"))


async def miembros(db: AsyncSession, id_solicitud) -> list[dict]:
    """Miembros vigentes del comité del expediente, con la marca del líder."""
    lider = await lider_expediente.lider_de_expediente(db, id_solicitud)
    id_lider = str(lider["id_usuario"]) if lider else None
    resultado = await db.execute(text("""
        SELECT cem.id_usuario, u.nombre, u.correo, u.estado, cem.fecha_inicio
        FROM comite_expediente_miembro cem
        JOIN usuario u ON u.id_usuario = cem.id_usuario
        WHERE cem.id_solicitud = :id_solicitud AND cem.fecha_fin IS NULL
        ORDER BY u.nombre;
    """), {"id_solicitud": str(id_solicitud)})
    filas = []
    for fila in resultado.mappings().all():
        fila = dict(fila)
        fila["id_usuario"] = str(fila["id_usuario"])
        fila["es_lider"] = bool(id_lider and fila["id_usuario"] == id_lider)
        filas.append(fila)
    return filas


async def elegibles(db: AsyncSession, id_solicitud) -> list[dict]:
    """Usuarios activos con rol Comité y si están impedidos para este expediente."""
    resultado = await db.execute(text(f"""
        SELECT u.id_usuario, u.nombre, u.correo,
               {sql_impedimento('CAST(:id_solicitud AS UUID)', expresion_usuario='u.id_usuario::TEXT')} AS impedimento
        FROM usuario u
        JOIN rol r ON r.id_rol = u.rol_id
        WHERE u.estado = 'Activo'
          AND {lider_expediente.SQL_ROL_COMITE}
        ORDER BY u.nombre;
    """), {"id_solicitud": str(id_solicitud)})
    filas = []
    for fila in resultado.mappings().all():
        fila = dict(fila)
        fila["id_usuario"] = str(fila["id_usuario"])
        motivo = fila.pop("impedimento", None)
        fila["impedido"] = MENSAJES_IMPARCIALIDAD.get(motivo) if motivo else None
        filas.append(fila)
    return filas


async def _expediente(db: AsyncSession, id_solicitud, bloquear: bool = False) -> dict:
    resultado = await db.execute(text(f"""
        SELECT s.id_solicitud, s.estado, COALESCE(s.numero_radicado, s.id_solicitud::TEXT) AS codigo
        FROM solicitud s
        WHERE s.id_solicitud = :id_solicitud AND s.deleted_at IS NULL
        {'FOR UPDATE' if bloquear else ''};
    """), {"id_solicitud": str(id_solicitud)})
    fila = resultado.mappings().first()
    if not fila:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="El expediente no existe o fue eliminado.")
    return dict(fila)


def _tiene_dictamen(estado) -> bool:
    return estados.normalizar(estado) in {estados.APROBADA, estados.RECHAZADA, estados.CERRADA}


async def consultar(db: AsyncSession, id_solicitud) -> dict:
    """Lo que necesita el diálogo del Coordinador: comité actual, líder y elegibles."""
    expediente = await _expediente(db, id_solicitud)
    lider = await lider_expediente.lider_de_expediente(db, id_solicitud)
    actuales = await miembros(db, id_solicitud)
    asignados = {m["id_usuario"] for m in actuales}
    lista = await elegibles(db, id_solicitud)
    for item in lista:
        item["asignado"] = item["id_usuario"] in asignados
    con_dictamen = _tiene_dictamen(expediente["estado"])
    return {
        "expediente_id": str(id_solicitud),
        "codigo": expediente["codigo"],
        "estado": expediente["estado"],
        "miembros": actuales,
        "lider": {"id_usuario": str(lider["id_usuario"]), "nombre": lider.get("nombre")} if lider else None,
        "elegibles": lista,
        # Con dictamen el comité queda fijo (salvo que falte el líder).
        "editable": not con_dictamen or not lider,
        "aviso": (
            "El expediente ya tiene dictamen: su comité queda fijo. Para cambiarlo, reabra el dictamen."
            if con_dictamen and lider else None
        ),
    }


async def asignar(db: AsyncSession, id_solicitud: UUID, ids_miembros: list, id_lider, actor: dict) -> dict:
    """El Coordinador fija los miembros del comité del expediente y su líder."""
    if not await lider_expediente.modo_por_expediente(db):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=lider_expediente.MENSAJE_FALTA_SQL)
    ids = []
    for valor in ids_miembros or []:
        try:
            identificador = str(UUID(str(valor)))
        except (TypeError, ValueError, AttributeError):
            raise HTTPException(status_code=422, detail="Los miembros deben ser identificadores válidos.")
        if identificador not in ids:
            ids.append(identificador)
    if not ids:
        raise HTTPException(status_code=422, detail="Elija al menos un miembro para el comité del expediente.")
    try:
        lider_id = str(UUID(str(id_lider)))
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Elija el líder del comité entre los miembros.")
    if lider_id not in ids:
        raise HTTPException(status_code=422, detail="El líder debe ser uno de los miembros del comité.")

    await db.execute(text("SELECT pg_advisory_xact_lock(76139521, 11);"))
    expediente = await _expediente(db, id_solicitud, bloquear=True)
    lider_actual = await lider_expediente.lider_de_expediente(db, id_solicitud)
    if _tiene_dictamen(expediente["estado"]) and lider_actual:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "El expediente ya tiene dictamen: su comité queda fijo porque el líder que "
                "decidió es quien firma. Si hubo un error, reabra el dictamen."
            ),
        )

    validos = {e["id_usuario"]: e for e in await elegibles(db, id_solicitud)}
    no_validos = [i for i in ids if i not in validos]
    if no_validos:
        raise HTTPException(
            status_code=422,
            detail="Solo se pueden elegir usuarios activos con rol Comité.",
        )
    impedidos = [validos[i]["nombre"] or validos[i]["correo"] for i in ids if validos[i]["impedido"]]
    if impedidos:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Están impedidos para este expediente (imparcialidad): " + ", ".join(impedidos) + ".",
        )

    await db.execute(text("""
        UPDATE comite_expediente_miembro SET fecha_fin = CURRENT_TIMESTAMP
        WHERE id_solicitud = :id_solicitud AND fecha_fin IS NULL
          AND NOT (id_usuario::TEXT = ANY(:ids));
    """), {"id_solicitud": str(id_solicitud), "ids": ids})
    for identificador in ids:
        await db.execute(text("""
            INSERT INTO comite_expediente_miembro (id_miembro, id_solicitud, id_usuario, asignado_por, fecha_inicio)
            SELECT :id_miembro, :id_solicitud, :id_usuario, :asignado_por, CURRENT_TIMESTAMP
            WHERE NOT EXISTS (
                SELECT 1 FROM comite_expediente_miembro
                WHERE id_solicitud = :id_solicitud AND id_usuario = :id_usuario AND fecha_fin IS NULL
            );
        """), {
            "id_miembro": str(uuid4()),
            "id_solicitud": str(id_solicitud),
            "id_usuario": identificador,
            "asignado_por": _id(actor) or None,
        })
    cambio = await lider_expediente.fijar(db, id_solicitud, lider_id, actor)
    await db.commit()
    nombre_lider = validos[lider_id]["nombre"] or validos[lider_id]["correo"]
    return {
        "mensaje": (
            f"Comité del expediente {expediente['codigo']} guardado: {len(ids)} miembro(s); "
            f"líder: {nombre_lider}."
        ),
        "miembros": await miembros(db, id_solicitud),
        "lider": {"id_usuario": lider_id, "nombre": nombre_lider},
        "certificados_reasignados": cambio.get("certificados_reasignados", []),
    }


async def terminar_por_reapertura(db: AsyncSession, id_solicitud) -> None:
    """Al reabrir el dictamen el comité de esa ronda termina (sin commit)."""
    await db.execute(text("""
        UPDATE comite_expediente_miembro SET fecha_fin = CURRENT_TIMESTAMP
        WHERE id_solicitud = :id_solicitud AND fecha_fin IS NULL;
    """), {"id_solicitud": str(id_solicitud)})


async def exigir_permiso_accion(db: AsyncSession, id_solicitud, accion: str, usuario: dict) -> None:
    """
    Quién puede registrar cada acción del Comité sobre el expediente:
    decidir y cerrar solo el líder; evaluar los miembros de su comité.
    """
    if accion in ACCIONES_DEL_COORDINADOR:
        return
    if _normalize_role_name((usuario or {}).get("role_name")) != "comite":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=MENSAJE_SOLO_CONSULTA)
    if accion in ACCIONES_SOLO_LIDER:
        lider = await lider_expediente.lider_de_expediente(db, id_solicitud)
        if not lider:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="El Coordinador aún no asigna el líder del comité de este expediente.",
            )
        if str(lider["id_usuario"]) != _id(usuario):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Solo el líder del comité de este expediente ({lider.get('nombre') or 'líder asignado'}) "
                    "puede decidir si se otorga la certificación y firmar."
                ),
            )
        return
    if not await es_miembro(db, id_solicitud, usuario):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No hace parte del comité que el Coordinador asignó a este expediente.",
        )
