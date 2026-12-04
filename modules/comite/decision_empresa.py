"""
Decisión del Comité para la empresa (03/12/2026).

"En empresa que aparezca algo donde se le notifique la decisión del comité y
pueda descargar el certificado, ya sea que fue aprobado o que no."

La empresa ve la decisión de sus solicitudes cuando ya es oficial: el líder
del comité firmó el acta (aprobada o no aprobada). Desde ahí descarga:
  · el acta firmada de la decisión (en los dos casos);
  · el certificado firmado, si se otorgó y ya está vigente;
  · el acta firmada de su apelación, si apeló (modules/apelaciones).

Solo ve las solicitudes de las empresas a las que está asociada y activa en
`user_empresa`; cualquier otra responde 404 (no se revela que existe).
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.security import require_role
from modules.comite.comite_acta_service import ComiteActaService
from modules.solicitudes import estado_solicitud as estados

router = APIRouter(prefix="/api/empresa/decisiones-comite", tags=["Decisión del Comité (empresa)"])

MENSAJE_NO_ENCONTRADA = "No se encontró una decisión del Comité para esta solicitud."

SQL_MIS_EMPRESAS = """
    SELECT ue.id_empresa FROM user_empresa ue
    WHERE ue.id_usuario::TEXT = :id_usuario AND ue.estado = 'Activo'
"""

SQL_DECISIONES = f"""
    SELECT s.id_solicitud, s.numero_radicado, s.estado,
           e.nombre AS empresa, n.codigo AS norma_codigo, n.nombre AS norma_nombre,
           d.accion, d.comentario, d.fecha AS fecha_decision,
           acta.version AS acta_version, acta.fecha_firma,
           COALESCE(fu.nombre, fu.correo) AS firmante,
           cert.id_certificado, cert.codigo_verificacion, cert.estado_certificado,
           cert.fecha_emision, cert.fecha_vencimiento, cert.firmado AS certificado_firmado,
           ap.id AS id_apelacion, ap.radicado AS apelacion_radicado,
           ap.estado AS apelacion_estado, ap.fallo AS apelacion_fallo,
           EXISTS (SELECT 1 FROM apelacion_acta aa WHERE aa.id_apelacion = ap.id) AS apelacion_acta
    FROM solicitud s
    JOIN empresa e ON e.id_empresa = s.id_empresa
    LEFT JOIN norma n ON n.id_norma = s.id_norma
    -- Decisión del Comité de la ronda vigente (después de la última reapertura).
    JOIN LATERAL (
        SELECT a.accion, a.datos->>'comentario' AS comentario, a.fecha
        FROM comite_accion a
        WHERE a.id_solicitud = s.id_solicitud
          AND a.accion IN ('aprobar', 'rechazar')
          AND a.fecha > COALESCE(
              (SELECT MAX(r.fecha) FROM comite_accion r
               WHERE r.id_solicitud = s.id_solicitud AND r.accion = 'reabrir-dictamen'),
              '-infinity'::timestamptz)
        ORDER BY a.fecha DESC
        LIMIT 1
    ) d ON TRUE
    -- Es oficial cuando el líder firmó el acta (la última versión).
    JOIN LATERAL (
        SELECT ca.version, ca.estado, ca.fecha_firma, ca.id_usuario_firmante
        FROM comite_acta ca
        WHERE ca.id_solicitud = s.id_solicitud
        ORDER BY ca.version DESC
        LIMIT 1
    ) acta ON acta.estado = 'FIRMADA'
    LEFT JOIN usuario fu ON fu.id_usuario = acta.id_usuario_firmante
    LEFT JOIN LATERAL (
        SELECT c.id_certificado, c.codigo_verificacion, TRIM(c.estado_certificado) AS estado_certificado,
               c.fecha_emision, c.fecha_vencimiento,
               (c.id_firmante IS NOT NULL AND c.huella_firmante IS NOT NULL
                AND c.codigo_hash IS NOT NULL AND c.huella_pdf IS NOT NULL) AS firmado
        FROM certificado c
        WHERE c.id_solicitud = s.id_solicitud OR c.id_certificado = s.id_certificado
        ORDER BY c.fecha_registro DESC NULLS LAST
        LIMIT 1
    ) cert ON TRUE
    LEFT JOIN LATERAL (
        SELECT ap.id, ap.radicado, ap.estado, ap.fallo
        FROM apelacion ap
        WHERE ap.id_solicitud = s.id_solicitud
        ORDER BY ap.fecha DESC NULLS LAST
        LIMIT 1
    ) ap ON TRUE
    WHERE s.deleted_at IS NULL
      AND s.id_empresa IN ({SQL_MIS_EMPRESAS})
"""

ESTADOS_APELACION_ABIERTA = {"ENVIADA", "EN_REVISION", "INFORMACION_SOLICITADA"}


def _id_usuario(usuario: dict) -> str:
    return str(usuario.get("id_usuario") or usuario.get("id") or "")


def preparar(fila: dict) -> dict:
    """Arma lo que ve la empresa: resultado, documentos y si puede apelar."""
    fila = dict(fila)
    aprobada_por_comite = fila.get("accion") == "aprobar"
    apelacion_estado = str(fila.get("apelacion_estado") or "").strip().upper()
    por_apelacion = (
        not aprobada_por_comite
        and estados.es(fila.get("estado"), estados.APROBADA)
        and fila.get("apelacion_fallo") is False
    )
    aprobada = aprobada_por_comite or por_apelacion
    certificado_disponible = bool(
        aprobada
        and fila.get("id_certificado")
        and fila.get("certificado_firmado")
        and str(fila.get("estado_certificado") or "").upper() == "VIGENTE"
    )
    if certificado_disponible:
        estado_certificado = "Disponible para descargar"
    elif aprobada and fila.get("id_certificado"):
        estado_certificado = (
            "Pendiente de la firma del líder del Comité"
            if str(fila.get("estado_certificado") or "").upper() == "PENDIENTE_FIRMA"
            else f"Certificado {str(fila.get('estado_certificado') or '').lower()}"
        )
    elif aprobada:
        estado_certificado = "En preparación"
    else:
        estado_certificado = None
    return {
        "id_solicitud": str(fila["id_solicitud"]),
        "numero_radicado": fila.get("numero_radicado"),
        "empresa": fila.get("empresa"),
        "norma": " ".join(filter(None, (fila.get("norma_codigo"), fila.get("norma_nombre")))) or None,
        "estado_solicitud": fila.get("estado"),
        "resultado": "aprobada" if aprobada else "no_aprobada",
        "texto_resultado": (
            "Certificación otorgada por apelación" if por_apelacion
            else "Certificación otorgada" if aprobada
            else "Certificación no otorgada"
        ),
        "por_apelacion": por_apelacion,
        "fundamento": fila.get("comentario"),
        "fecha_decision": fila.get("fecha_decision"),
        "fecha_firma": fila.get("fecha_firma"),
        "firmante": fila.get("firmante"),
        "acta_disponible": True,
        "certificado": {
            "id_certificado": str(fila["id_certificado"]) if fila.get("id_certificado") else None,
            "codigo_verificacion": fila.get("codigo_verificacion"),
            "fecha_emision": fila.get("fecha_emision"),
            "fecha_vencimiento": fila.get("fecha_vencimiento"),
            "disponible": certificado_disponible,
            "estado": estado_certificado,
        } if aprobada else None,
        "apelacion": {
            "id_apelacion": str(fila["id_apelacion"]),
            "radicado": fila.get("apelacion_radicado"),
            "estado": apelacion_estado,
            "en_tramite": apelacion_estado in ESTADOS_APELACION_ABIERTA,
            "acta_disponible": bool(fila.get("apelacion_acta")),
        } if fila.get("id_apelacion") else None,
        # Solo una solicitud rechazada y sin apelación se puede apelar.
        "puede_apelar": (
            not aprobada
            and not fila.get("id_apelacion")
            and estados.es(fila.get("estado"), estados.RECHAZADA)
        ),
    }


async def decisiones_de_mi_empresa(db: AsyncSession, usuario: dict) -> list[dict]:
    resultado = await db.execute(
        text(SQL_DECISIONES + "\n    ORDER BY acta.fecha_firma DESC NULLS LAST;"),
        {"id_usuario": _id_usuario(usuario)},
    )
    return [preparar(fila) for fila in resultado.mappings().all()]


async def exigir_decision_propia(db: AsyncSession, id_solicitud: UUID, usuario: dict) -> dict:
    """404 si la solicitud no es de su empresa o no tiene una decisión firmada."""
    resultado = await db.execute(
        text(SQL_DECISIONES + "\n      AND s.id_solicitud = :id_solicitud;"),
        {"id_usuario": _id_usuario(usuario), "id_solicitud": str(id_solicitud)},
    )
    fila = resultado.mappings().first()
    if not fila:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=MENSAJE_NO_ENCONTRADA)
    return preparar(fila)


@router.get("/")
async def consultar_mis_decisiones(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(["empresa"])),
):
    """Decisiones firmadas del Comité sobre las solicitudes de mi empresa."""
    decisiones = await decisiones_de_mi_empresa(db, current_user)
    return {"total": len(decisiones), "decisiones": decisiones}


@router.get("/{id_solicitud}/acta")
async def descargar_acta_de_la_decision(
    id_solicitud: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(["empresa"])),
):
    """Acta firmada por el líder del Comité con la decisión (otorgada o no)."""
    decision = await exigir_decision_propia(db, id_solicitud, current_user)
    contenido, version = await ComiteActaService(db).descargar_firmada(id_solicitud)
    nombre = f"acta-comite-{decision.get('numero_radicado') or id_solicitud}-v{version}.pdf"
    return Response(
        content=contenido,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{nombre}"', "Cache-Control": "no-store"},
    )
