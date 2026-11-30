import asyncio
import hashlib
import hmac
import os
import re
import tempfile
from datetime import date, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core import almacen_archivos
from core.config import settings
from core.security import _normalize_role_name
from modules.auth.dependencies import exigir_auditor_asignado, filtro_auditor_asignado
from modules.certificados.certificados_pdf import generar_pdf_certificado
from modules.certificados.firma_pades import FirmaPadesError, firmar_pdf_pades
from modules.certificados.firma_service import FirmaService


def clave_pdf_firmado(id_certificado) -> str:
    """Clave del PDF firmado en el almacén compartido (independiente de CERTIFICADOS_STORAGE_DIR)."""
    return f"storage/certificados_firmados/{id_certificado}.pdf"


ESTADO_PENDIENTE_FIRMA = "PENDIENTE_FIRMA"
# Desde esta fecha el PDF firmado sale con el diseño de la constancia pública.
# Los vigentes firmados antes pueden re-firmarse (refirmar=True) para
# actualizar su PDF sin cambiar código, fechas ni estado.
FECHA_DISENO_INSTITUCIONAL = date(2026, 11, 30)
MOTIVO_REFIRMA = "PDF re-firmado con el diseño institucional"
ESTADO_VIGENTE = "VIGENTE"
ESTADO_SUSPENDIDO = "SUSPENDIDO"
ESTADOS_VISIBLES_PUBLICOS = {ESTADO_VIGENTE}
ROLES_COMITE = {"comite", "comitedecertificacion"}

# Criterio único de "certificado visible en el portal público": publicado,
# firmado por el líder del comité (PAdES), vigente y de una empresa activa.
# Todas las consultas públicas usan este mismo criterio para que "Publicados"
# y la consulta por código coincidan.
_CRITERIO_PUBLICO_SQL = (
    "{p}publico_certificado IS TRUE"
    " AND {p}id_firmante IS NOT NULL"
    " AND {p}huella_firmante IS NOT NULL"
    " AND {p}codigo_hash IS NOT NULL"
    " AND {p}huella_pdf IS NOT NULL"
    " AND TRIM(UPPER({p}estado_certificado)) = 'VIGENTE'"
    " AND {p}fecha_vencimiento >= CURRENT_DATE"
    " AND NOT EXISTS ("
    "SELECT 1 FROM solicitud s_pub JOIN empresa e_pub ON e_pub.id_empresa = s_pub.id_empresa"
    " WHERE (s_pub.id_solicitud = {p}id_solicitud OR s_pub.id_certificado = {p}id_certificado)"
    " AND LOWER(TRIM(COALESCE(e_pub.estado, 'Activa'))) <> 'activa')"
)
CRITERIO_PUBLICO = _CRITERIO_PUBLICO_SQL.format(p="certificado.")
CRITERIO_PUBLICO_C = _CRITERIO_PUBLICO_SQL.format(p="c.")


def es_usuario_empresa(usuario: dict) -> bool:
    return _normalize_role_name(usuario.get("role_name")) == "empresa"


def es_usuario_publico(usuario: dict) -> bool:
    return _normalize_role_name(usuario.get("role_name")) in {"public", "publico"}


def es_usuario_comite(usuario: dict) -> bool:
    return _normalize_role_name(usuario.get("role_name")) in ROLES_COMITE


def certificado_esta_vigente(certificado: dict, hoy: date | None = None) -> bool:
    fecha_vencimiento = certificado.get("fecha_vencimiento")
    if isinstance(fecha_vencimiento, str):
        try:
            fecha_vencimiento = date.fromisoformat(fecha_vencimiento[:10])
        except ValueError:
            return False
    return (
        str(certificado.get("estado_certificado", "")).strip().upper() == ESTADO_VIGENTE
        and fecha_vencimiento is not None
        and fecha_vencimiento >= (hoy or date.today())
    )


def validar_transicion(estado_actual: str, estado_nuevo: str) -> None:
    actual = (estado_actual or "").strip().upper()
    nuevo = (estado_nuevo or "").strip().upper()
    permitidas = {
        ESTADO_VIGENTE: {ESTADO_SUSPENDIDO, "CANCELADO"},
        ESTADO_SUSPENDIDO: {ESTADO_VIGENTE, "CANCELADO"},
    }
    if nuevo not in permitidas.get(actual, set()):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"No se permite cambiar el certificado de {actual} a {nuevo}.",
        )


class CertificadosService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def _empresas_del_usuario(self, usuario: dict) -> list[str]:
        resultado = await self.db.execute(text("""
            SELECT id_empresa
            FROM user_empresa
            WHERE id_usuario = :id_usuario AND estado = 'Activo';
        """), {"id_usuario": str(usuario.get("id_usuario"))})
        return [str(fila["id_empresa"]) for fila in resultado.mappings().all()]

    async def _obtener(self, id_certificado: UUID | str, usuario: dict | None = None) -> dict:
        resultado = await self.db.execute(text("""
            SELECT
                c.id_certificado, c.codigo_verificacion, c.id_comite,
                c.url_certificado, c.fecha_vencimiento, TRIM(c.estado_certificado) AS estado_certificado,
                c.fecha_emision, c.publico_certificado, c.id_solicitud,
                c.fecha_registro, c.fecha_revocacion,
                c.id_asignacion_lider, c.id_firmante, c.huella_firmante,
                c.codigo_hash, c.huella_pdf, firmante.nombre AS nombre_firmante,
                firmante.nombre AS firmante, c.huella_firmante AS huella_certificado,
                s.numero_radicado, s.id_empresa,
                e.nombre AS empresa, e.nit,
                n.codigo AS norma_codigo, n.nombre AS norma,
                n.version AS norma_version,
                e.estado AS estado_empresa
            FROM certificado c
            JOIN solicitud s ON s.id_solicitud = c.id_solicitud
            JOIN empresa e ON e.id_empresa = s.id_empresa
            LEFT JOIN norma n ON n.id_norma = s.id_norma
            LEFT JOIN usuario firmante ON firmante.id_usuario = c.id_firmante
            WHERE c.id_certificado = :id_certificado;
        """), {"id_certificado": str(id_certificado)})
        certificado = resultado.mappings().first()
        if not certificado:
            raise HTTPException(status_code=404, detail="Certificado no encontrado.")
        certificado = dict(certificado)

        if usuario and es_usuario_publico(usuario):
            if not certificado.get("publico_certificado") or not certificado_esta_vigente(certificado):
                raise HTTPException(status_code=404, detail="Certificado no encontrado.")
            if (
                not certificado.get("id_firmante")
                or not certificado.get("huella_firmante")
                or not certificado.get("codigo_hash")
                or not certificado.get("huella_pdf")
            ):
                raise HTTPException(status_code=404, detail="Certificado no encontrado.")
            campos_publicos = {
                "codigo_verificacion", "estado_certificado", "fecha_emision",
                "fecha_vencimiento", "numero_radicado", "empresa", "nit",
                "norma_codigo", "norma", "norma_version", "estado_empresa",
                "firmante", "huella_pdf", "huella_certificado",
            }
            return {campo: valor for campo, valor in certificado.items() if campo in campos_publicos}

        if usuario and es_usuario_empresa(usuario):
            empresas = await self._empresas_del_usuario(usuario)
            if str(certificado["id_empresa"]) not in empresas:
                raise HTTPException(status_code=404, detail="Certificado no encontrado.")
        if usuario and certificado.get("id_solicitud"):
            # Auditor: solo los certificados de sus solicitudes asignadas.
            await exigir_auditor_asignado(
                self.db, usuario, certificado["id_solicitud"], "Certificado no encontrado."
            )
        if usuario and es_usuario_comite(usuario) and certificado.get("id_solicitud"):
            # Imparcialidad: el miembro impedido no lo ve (404), salvo que sea
            # el líder del comité del expediente (debe firmarlo).
            from modules.comite.imparcialidad import motivo_impedimento
            from modules.comite.lider_expediente import es_lider_del_expediente

            if await motivo_impedimento(self.db, certificado["id_solicitud"], usuario) and not (
                await es_lider_del_expediente(self.db, certificado["id_solicitud"], usuario)
            ):
                raise HTTPException(status_code=404, detail="Certificado no encontrado.")
        return certificado

    async def listar(self, usuario: dict, limite: int = 100, desplazamiento: int = 0) -> list[dict]:
        params: dict = {"limite": limite, "desplazamiento": desplazamiento}
        if es_usuario_publico(usuario):
            resultado = await self.db.execute(text(f"""
                SELECT c.codigo_verificacion, TRIM(c.estado_certificado) AS estado_certificado,
                       c.fecha_emision, c.fecha_vencimiento,
                       s.numero_radicado, e.nombre AS empresa, e.nit,
                       n.codigo AS norma_codigo
                FROM certificado c
                JOIN solicitud s ON s.id_solicitud = c.id_solicitud
                JOIN empresa e ON e.id_empresa = s.id_empresa
                LEFT JOIN norma n ON n.id_norma = s.id_norma
                WHERE {CRITERIO_PUBLICO_C}
                ORDER BY c.fecha_emision DESC NULLS LAST
                LIMIT :limite OFFSET :desplazamiento;
            """), params)
            return [dict(fila) for fila in resultado.mappings().all()]

        filtro_lider = ""
        params.update({
            "id_usuario_refirma": str(usuario.get("id_usuario") or ""),
            "fecha_diseno": FECHA_DISENO_INSTITUCIONAL,
            "motivo_refirma": MOTIVO_REFIRMA + "%",
        })
        if es_usuario_comite(usuario):
            # El Comité consulta los certificados expedidos (vigentes,
            # suspendidos y cancelados, CER-011); cada líder ve además los
            # pendientes de firma de los expedientes donde ES el líder
            # (asignación vigente del certificado a su nombre). 17/11/2026.
            # Imparcialidad: no le aparecen los de expedientes en los que está
            # impedido, salvo los que debe firmar como líder.
            from modules.comite.imparcialidad import filtro_visible

            filtro_lider = """
                AND (
                    TRIM(UPPER(c.estado_certificado)) IN (:estado_vigente, :estado_suspendido, 'CANCELADO')
                    OR (TRIM(UPPER(c.estado_certificado)) = :estado_pendiente
                        AND EXISTS (
                            SELECT 1 FROM asignacion_lider_comite al
                            WHERE al.id_asignacion = c.id_asignacion_lider
                              AND al.fecha_fin IS NULL
                              AND al.id_usuario::TEXT = :id_usuario_lider
                        ))
                )
            """
            params.update({
                "estado_vigente": ESTADO_VIGENTE,
                "estado_suspendido": ESTADO_SUSPENDIDO,
                "estado_pendiente": ESTADO_PENDIENTE_FIRMA,
                "id_usuario_lider": str(usuario.get("id_usuario") or ""),
            })
            filtro_lider += filtro_visible(usuario, "c.id_solicitud", params, permitir_lider=True)

        filtro_empresa = ""
        if es_usuario_empresa(usuario):
            empresas = await self._empresas_del_usuario(usuario)
            if not empresas:
                return []
            filtro_empresa = " AND s.id_empresa IN (" + ", ".join(
                f":empresa_{i}" for i in range(len(empresas))
            ) + ")"
            params.update({f"empresa_{i}": empresa for i, empresa in enumerate(empresas)})

        # Auditor (QA 18/11/2026): solo los certificados de las solicitudes en
        # las que está asignado; 403 si su registro no está aprobado.
        solo_asignadas = await filtro_auditor_asignado(self.db, usuario, "c.id_solicitud", params)
        if solo_asignadas:
            filtro_empresa += " AND " + solo_asignadas

        resultado = await self.db.execute(text(f"""
            SELECT
                c.id_certificado, c.codigo_verificacion, c.fecha_emision,
                c.fecha_vencimiento, TRIM(c.estado_certificado) AS estado_certificado, c.publico_certificado,
                c.id_solicitud, s.numero_radicado,
                -- Pendiente de firma sin líder del comité vigente: el
                -- Coordinador debe elegir el líder de ese expediente.
                (TRIM(UPPER(c.estado_certificado)) = 'PENDIENTE_FIRMA' AND NOT EXISTS (
                    SELECT 1 FROM asignacion_lider_comite sl
                    WHERE sl.id_asignacion = c.id_asignacion_lider AND sl.fecha_fin IS NULL
                )) AS sin_lider,
                -- Vigente firmado antes del diseño institucional y cuyo líder
                -- vigente es quien consulta: puede volver a firmarlo.
                (TRIM(UPPER(c.estado_certificado)) = 'VIGENTE'
                 AND c.fecha_vencimiento >= CURRENT_DATE
                 AND EXISTS (
                    SELECT 1 FROM asignacion_lider_comite rl
                    WHERE rl.id_asignacion = c.id_asignacion_lider AND rl.fecha_fin IS NULL
                      AND rl.id_usuario::TEXT = :id_usuario_refirma
                 )
                 AND NOT EXISTS (
                    SELECT 1 FROM historial_certificado hr
                    WHERE hr.id_certificado = c.id_certificado
                      AND hr.fecha >= :fecha_diseno
                      AND (hr.motivo LIKE 'Firma digital PAdES%' OR hr.motivo LIKE :motivo_refirma)
                 )) AS requiere_refirma,
                e.nombre AS empresa, e.nit, n.codigo AS norma_codigo,
                -- Ubicación (filtros de ciudad, departamento y país): la ciudad
                -- de la empresa y las de las sedes incluidas en la solicitud.
                e.ciudad AS empresa_ciudad,
                COALESCE(ARRAY(SELECT DISTINCT se.ciudad FROM solicitud_sede ss
                               JOIN sede_empresa se ON se.id_sede = ss.id_sede
                               WHERE ss.id_solicitud = s.id_solicitud AND ss.estado <> 'Excluida'
                                 AND se.ciudad IS NOT NULL), '{{}}') AS sedes_ciudades,
                COALESCE(ARRAY(SELECT DISTINCT se.departamento FROM solicitud_sede ss
                               JOIN sede_empresa se ON se.id_sede = ss.id_sede
                               WHERE ss.id_solicitud = s.id_solicitud AND ss.estado <> 'Excluida'
                                 AND se.departamento IS NOT NULL), '{{}}') AS sedes_departamentos,
                COALESCE(ARRAY(SELECT DISTINCT se.pais FROM solicitud_sede ss
                               JOIN sede_empresa se ON se.id_sede = ss.id_sede
                               WHERE ss.id_solicitud = s.id_solicitud AND ss.estado <> 'Excluida'
                                 AND se.pais IS NOT NULL), '{{}}') AS sedes_paises
            FROM certificado c
            JOIN solicitud s ON s.id_solicitud = c.id_solicitud
            JOIN empresa e ON e.id_empresa = s.id_empresa
            LEFT JOIN norma n ON n.id_norma = s.id_norma
            WHERE 1 = 1 {filtro_empresa} {filtro_lider}
            ORDER BY c.fecha_emision DESC NULLS LAST, c.fecha_registro DESC
            LIMIT :limite OFFSET :desplazamiento;
        """), params)
        return [dict(fila) for fila in resultado.mappings().all()]

    async def listar_lideres_comite(self) -> list[dict]:
        resultado = await self.db.execute(text("""
            SELECT u.id_usuario, u.nombre, u.correo
            FROM usuario u
            JOIN rol r ON r.id_rol = u.rol_id
            WHERE u.estado = 'Activo'
              AND LOWER(TRANSLATE(r.nombre, 'ÁÉÍÓÚáéíóú', 'AEIOUaeiou'))
                  IN ('comite', 'comite de certificacion')
            ORDER BY u.nombre;
        """))
        return [dict(fila) for fila in resultado.mappings().all()]

    async def validar_lider_actual(self, usuario: dict) -> dict:
        lider = await self.lider_comite_actual()
        if not lider or str(lider["id_usuario"]) != str(usuario.get("id_usuario")):
            raise HTTPException(
                status_code=403,
                detail="Solo el líder activo del Comité puede consultar certificados pendientes de firma.",
            )
        return lider

    async def validar_lider_asignado(
        self, id_certificado: UUID, usuario: dict, refirmar: bool = False
    ) -> None:
        resultado = await self.db.execute(text("""
            SELECT TRIM(c.estado_certificado) AS estado_certificado, u.id_usuario, r.id_rol AS id_rol_comite
            FROM certificado c
            LEFT JOIN asignacion_lider_comite a
              ON a.id_asignacion = c.id_asignacion_lider
             AND a.fecha_fin IS NULL
            LEFT JOIN usuario u
              ON u.id_usuario = a.id_usuario
             AND u.estado = 'Activo'
            LEFT JOIN rol r
              ON r.id_rol = u.rol_id
             AND LOWER(TRANSLATE(r.nombre, 'ÁÉÍÓÚáéíóú', 'AEIOUaeiou'))
                 IN ('comite', 'comite de certificacion')
            WHERE c.id_certificado = :id_certificado;
        """), {"id_certificado": str(id_certificado)})
        certificado = resultado.mappings().first()
        if not certificado:
            raise HTTPException(status_code=404, detail="Certificado no encontrado.")
        estado = str(certificado["estado_certificado"]).strip().upper()
        if refirmar and estado != ESTADO_VIGENTE:
            raise HTTPException(status_code=409, detail="Solo se puede volver a firmar un certificado vigente.")
        if not refirmar and estado != ESTADO_PENDIENTE_FIRMA:
            raise HTTPException(status_code=409, detail="El certificado ya no está pendiente de firma.")
        if not certificado["id_usuario"]:
            raise HTTPException(
                status_code=409,
                detail="El certificado no tiene líder del comité vigente: el Coordinador debe asignarlo.",
            )
        if not certificado["id_rol_comite"]:
            raise HTTPException(status_code=409, detail="El líder asignado ya no tiene un rol activo del Comité.")
        if str(certificado["id_usuario"]) != str(usuario.get("id_usuario")):
            raise HTTPException(
                status_code=403,
                detail="Solo el líder del Comité asignado a este certificado puede firmarlo.",
            )

    async def lider_comite_actual(self) -> dict | None:
        resultado = await self.db.execute(text("""
            SELECT a.id_asignacion, a.id_usuario, a.fecha_inicio,
                   u.nombre, u.correo
            FROM asignacion_lider_comite a
            JOIN usuario u ON u.id_usuario = a.id_usuario
            JOIN rol r ON r.id_rol = u.rol_id
            WHERE a.fecha_fin IS NULL
              AND u.estado = 'Activo'
              -- Solo el líder global (las filas con id_solicitud son por expediente).
              AND (to_jsonb(a)->>'id_solicitud') IS NULL
              AND LOWER(TRANSLATE(r.nombre, 'ÁÉÍÓÚáéíóú', 'AEIOUaeiou'))
                  IN ('comite', 'comite de certificacion')
            ORDER BY a.fecha_inicio DESC
            LIMIT 1;
        """))
        fila = resultado.mappings().first()
        return dict(fila) if fila else None

    async def mi_liderazgo(self, usuario: dict) -> dict:
        """
        ¿Es líder? Con el SQL de líder por expediente: si es el líder vigente
        de algún expediente. Sin el SQL: si es el líder global (como antes).
        """
        from modules.comite.lider_expediente import SQL_MODO_POR_EXPEDIENTE

        lider = await self.lider_comite_actual()
        resultado = await self.db.execute(text(f"""
            SELECT {SQL_MODO_POR_EXPEDIENTE} AS por_expediente,
                   (SELECT COUNT(*) FROM asignacion_lider_comite a
                    WHERE a.fecha_fin IS NULL
                      AND (to_jsonb(a)->>'id_solicitud') IS NOT NULL
                      AND a.id_usuario::TEXT = :id_usuario) AS expedientes,
                   -- Certificados que esta persona debe firmar o volver a
                   -- firmar con una asignación vigente (aunque sea anterior al
                   -- modo por expediente): también la hacen líder en la vista.
                   (SELECT COUNT(*) FROM certificado c
                    JOIN asignacion_lider_comite a
                      ON a.id_asignacion = c.id_asignacion_lider AND a.fecha_fin IS NULL
                    WHERE a.id_usuario::TEXT = :id_usuario
                      AND (TRIM(UPPER(c.estado_certificado)) = 'PENDIENTE_FIRMA'
                           OR (TRIM(UPPER(c.estado_certificado)) = 'VIGENTE'
                               AND c.fecha_vencimiento >= CURRENT_DATE
                               AND NOT EXISTS (
                                   SELECT 1 FROM historial_certificado hr
                                   WHERE hr.id_certificado = c.id_certificado
                                     AND hr.fecha >= :fecha_diseno
                                     AND (hr.motivo LIKE 'Firma digital PAdES%'
                                          OR hr.motivo LIKE :motivo_refirma))))) AS certificados;
        """), {
            "id_usuario": str(usuario.get("id_usuario") or ""),
            "fecha_diseno": FECHA_DISENO_INSTITUCIONAL,
            "motivo_refirma": MOTIVO_REFIRMA + "%",
        })
        fila = resultado.mappings().first() or {}
        por_expediente = bool(fila.get("por_expediente"))
        expedientes = int(fila.get("expedientes") or 0)
        certificados_por_firmar = int(fila.get("certificados") or 0)
        es_lider_global = bool(lider and str(lider["id_usuario"]) == str(usuario.get("id_usuario")))
        es_persona_asignada = (
            (expedientes > 0 or certificados_por_firmar > 0) if por_expediente else es_lider_global
        )
        rol = _normalize_role_name(usuario.get("role_name"))
        if lider and rol not in {"admin"} and not es_lider_global:
            lider = {"nombre": lider["nombre"]}
        return {
            "es_lider": es_persona_asignada,
            "lider": None if por_expediente else lider,
            "lider_por_expediente": por_expediente,
            "expedientes_liderados": expedientes,
        }

    async def asignar_lider_comite(self, id_usuario: UUID, actor: dict) -> dict:
        """Líder GLOBAL (compatibilidad mientras no se aplique el SQL de líder por expediente)."""
        from modules.comite.lider_expediente import SQL_MODO_POR_EXPEDIENTE

        await self.db.execute(text("SELECT pg_advisory_xact_lock(76139521, 11);"))
        candidato = await self.db.execute(text("""
            SELECT u.id_usuario, u.nombre, u.correo
            FROM usuario u
            JOIN rol r ON r.id_rol = u.rol_id
            WHERE u.id_usuario = :id_usuario
              AND u.estado = 'Activo'
              AND LOWER(TRANSLATE(r.nombre, 'ÁÉÍÓÚáéíóú', 'AEIOUaeiou'))
                  IN ('comite', 'comite de certificacion')
            FOR UPDATE OF u;
        """), {"id_usuario": str(id_usuario)})
        lider = candidato.mappings().first()
        if not lider:
            raise HTTPException(
                status_code=422,
                detail="El líder debe ser un usuario activo con rol Comité.",
            )

        actual = await self.db.execute(text("""
            SELECT a.id_asignacion, a.id_usuario
            FROM asignacion_lider_comite a
            WHERE a.fecha_fin IS NULL
              AND (to_jsonb(a)->>'id_solicitud') IS NULL
            FOR UPDATE;
        """))
        asignacion_actual = actual.mappings().first()
        if (
            asignacion_actual
            and str(asignacion_actual["id_usuario"]) == str(id_usuario)
        ):
            await self.db.commit()
            return await self.lider_comite_actual()

        if asignacion_actual:
            await self.db.execute(text("""
                UPDATE asignacion_lider_comite
                SET fecha_fin = CURRENT_TIMESTAMP
                WHERE id_asignacion = :id_asignacion;
            """), {"id_asignacion": str(asignacion_actual["id_asignacion"])})

        nueva_asignacion = uuid4()
        await self.db.execute(text("""
            INSERT INTO asignacion_lider_comite (
                id_asignacion, id_usuario, asignado_por, fecha_inicio
            ) VALUES (
                :id_asignacion, :id_usuario, :asignado_por, CURRENT_TIMESTAMP
            );
        """), {
            "id_asignacion": str(nueva_asignacion),
            "id_usuario": str(id_usuario),
            "asignado_por": str(actor.get("id_usuario")),
        })

        pendientes = await self.db.execute(text("""
            UPDATE certificado
            SET id_asignacion_lider = :id_asignacion
            WHERE TRIM(UPPER(estado_certificado)) = :estado
              -- Con líder por expediente, los "sin líder" esperan a que el
              -- Coordinador elija el de su expediente: el global no los toma.
              AND (id_asignacion_lider = :anterior
                   OR (id_asignacion_lider IS NULL AND NOT {SQL_MODO_POR_EXPEDIENTE}))
            RETURNING id_certificado, codigo_verificacion;
        """.replace("{SQL_MODO_POR_EXPEDIENTE}", SQL_MODO_POR_EXPEDIENTE)), {
            "id_asignacion": str(nueva_asignacion),
            "estado": ESTADO_PENDIENTE_FIRMA,
            "anterior": str(asignacion_actual["id_asignacion"]) if asignacion_actual else None,
        })
        for certificado in pendientes.mappings().all():
            await self._registrar_historial(
                certificado["id_certificado"],
                ESTADO_PENDIENTE_FIRMA,
                ESTADO_PENDIENTE_FIRMA,
                actor,
                f"Líder de firma asignado: {lider['nombre']} ({lider['correo']}).",
            )

        await self.db.commit()
        return await self.lider_comite_actual()

    async def crear(
        self,
        data,
        usuario: dict,
        detalle_inicial: str | None = None,
        es_renovacion: bool = False,
    ) -> dict:
        solicitud_resultado = await self.db.execute(text("""
            SELECT id_solicitud, estado
            FROM solicitud
            WHERE id_solicitud = :id_solicitud
            FOR UPDATE
        """), {"id_solicitud": str(data.id_solicitud)})
        solicitud = solicitud_resultado.mappings().first()
        if not solicitud:
            raise HTTPException(status_code=404, detail="Solicitud no encontrada.")
        if str(solicitud["estado"]).strip().upper() not in {"APROBADA", "APROBADO", "CERTIFICADA"}:
            raise HTTPException(
                status_code=409,
                detail="Solo se puede generar un certificado para una solicitud aprobada.",
            )
        if not es_renovacion:
            certificado_existente = await self.db.execute(text("""
                SELECT id_certificado
                FROM certificado
                WHERE id_solicitud = :id_solicitud
                LIMIT 1;
            """), {"id_solicitud": str(data.id_solicitud)})
            if certificado_existente.scalar_one_or_none():
                raise HTTPException(
                    status_code=409,
                    detail="La solicitud ya tiene un certificado. Use la operación de renovación.",
                )

        # Firma el líder del comité de ESTE expediente. Con el SQL de líder
        # por expediente, si aún no lo tiene el certificado queda "sin líder"
        # (PENDIENTE_FIRMA con id_asignacion_lider NULL) y el Coordinador lo
        # asigna desde el Comité. Sin el SQL se usa el líder global.
        from modules.comite.lider_expediente import lider_de_expediente, modo_por_expediente

        asignacion = await lider_de_expediente(self.db, data.id_solicitud)
        if not asignacion and not await modo_por_expediente(self.db):
            raise HTTPException(
                status_code=409,
                detail="Asigne primero un líder activo del Comité para la firma de certificados.",
            )

        consecutivo_resultado = await self.db.execute(text("SELECT nextval('certificado_codigo_seq');"))
        consecutivo = consecutivo_resultado.scalar_one()
        hoy = date.today()
        codigo = f"CS-{hoy.year}-{consecutivo:06d}"
        codigo_hash = hashlib.sha256(codigo.encode("utf-8")).hexdigest()
        fecha_vencimiento = data.fecha_vencimiento
        if fecha_vencimiento <= hoy:
            raise HTTPException(status_code=422, detail="La fecha de vencimiento debe ser futura.")

        id_certificado = uuid4()
        resultado = await self.db.execute(text("""
            INSERT INTO certificado (
                id_certificado, codigo_hash, id_comite, fecha_vencimiento,
                estado_certificado, fecha_emision, publico_certificado,
                id_solicitud, fecha_registro, codigo_verificacion,
                id_asignacion_lider
            ) VALUES (
                :id_certificado, :codigo_hash, :id_comite, :fecha_vencimiento,
                :estado, NULL, FALSE,
                :id_solicitud, CURRENT_TIMESTAMP, :codigo,
                :id_asignacion_lider
            )
            RETURNING id_certificado;
        """), {
            "id_certificado": str(id_certificado),
            "codigo_hash": codigo_hash,
            "id_comite": None,
            "fecha_vencimiento": fecha_vencimiento,
            "estado": ESTADO_PENDIENTE_FIRMA,
            "id_solicitud": str(data.id_solicitud),
            "codigo": codigo,
            "id_asignacion_lider": str(asignacion["id_asignacion"]) if asignacion else None,
        })
        detalle = detalle_inicial or "Certificado generado; pendiente de firma digital."
        if not asignacion:
            detalle += " Sin líder del comité: el Coordinador debe asignarlo."
        await self._registrar_historial(
            id_certificado, None, ESTADO_PENDIENTE_FIRMA, usuario, detalle,
        )
        await self.db.commit()
        return await self._obtener(resultado.scalar_one())

    # Vigencia del borrador que se crea solo al aprobar (3 años; el
    # Coordinador puede renovarlo o ajustarlo después).
    VIGENCIA_BORRADOR_ANIOS = 3

    async def crear_borrador_automatico(self, id_solicitud: UUID, usuario: dict) -> dict:
        """
        Al aprobarse una solicitud en el Comité se crea solo el borrador del
        certificado (pendiente de firma) para que llegue al panel del líder.

        No lanza errores: si la solicitud ya tiene certificado o si no hay
        líder asignado, devuelve el motivo para que el Coordinador lo genere a
        mano desde Gestión de certificados. Ya no exige una línea de alcance.
        """
        existente = await self.db.execute(text("""
            SELECT codigo_verificacion FROM certificado
            WHERE id_solicitud = :id_solicitud LIMIT 1;
        """), {"id_solicitud": str(id_solicitud)})
        codigo = existente.scalar_one_or_none()
        if codigo:
            return {"creado": False, "motivo": f"La solicitud ya tiene el certificado {codigo}."}

        hoy = date.today()
        try:
            vencimiento = hoy.replace(year=hoy.year + self.VIGENCIA_BORRADOR_ANIOS)
        except ValueError:  # 29 de febrero
            vencimiento = hoy.replace(year=hoy.year + self.VIGENCIA_BORRADOR_ANIOS, day=28)

        from modules.certificados.certificados_schema import CertificadoCrear

        try:
            certificado = await self.crear(
                CertificadoCrear(id_solicitud=id_solicitud, fecha_vencimiento=vencimiento),
                usuario,
                detalle_inicial="Borrador creado automáticamente al aprobar el Comité; pendiente de firma del líder.",
            )
        except HTTPException as error:
            await self.db.rollback()
            return {"creado": False, "motivo": str(error.detail)}
        return {
            "creado": True,
            "codigo_verificacion": certificado.get("codigo_verificacion"),
            # Con líder por expediente puede quedar sin líder hasta que el Coordinador lo elija.
            "sin_lider": not certificado.get("id_asignacion_lider"),
        }

    async def renovar(self, id_certificado: UUID, fecha_vencimiento: date, usuario: dict) -> dict:
        from modules.certificados.certificados_schema import CertificadoCrear

        anterior = await self._obtener(id_certificado, usuario)
        if str(anterior["estado_certificado"]).strip().upper() not in {ESTADO_VIGENTE, "VENCIDO"}:
            raise HTTPException(status_code=409, detail="Solo se puede renovar un certificado vigente o vencido.")
        if (
            anterior["fecha_vencimiento"]
            and fecha_vencimiento <= anterior["fecha_vencimiento"]
        ):
            raise HTTPException(
                status_code=422,
                detail="La fecha de vencimiento de la renovación debe ampliar el ciclo actual.",
            )
        return await self.crear(
            CertificadoCrear(
                id_solicitud=anterior["id_solicitud"],
                fecha_vencimiento=fecha_vencimiento,
            ),
            usuario,
            f"Renovación del certificado {anterior['codigo_verificacion']}; pendiente de firma digital.",
            es_renovacion=True,
        )

    async def firmar_con_lider_asignado(
        self, id_certificado: UUID, usuario: dict, firma: dict | None = None, refirmar: bool = False
    ) -> dict:
        """Firma (PAdES) el certificado pendiente con el líder asignado.

        `refirmar=True` vuelve a firmar un certificado VIGENTE para actualizar
        su PDF al diseño actual: conserva la fecha de emisión, el estado y la
        publicación; solo cambian el archivo y sus huellas.
        """
        await self.db.execute(text("SELECT pg_advisory_xact_lock(76139521, 11);"))
        resultado = await self.db.execute(text("""
            SELECT TRIM(c.estado_certificado) AS estado_certificado, c.id_asignacion_lider,
                   a.id_usuario AS id_lider, u.nombre AS nombre_lider,
                   u.correo AS correo_lider
            FROM certificado c
            JOIN asignacion_lider_comite a
              ON a.id_asignacion = c.id_asignacion_lider
             AND a.fecha_fin IS NULL
            JOIN usuario u ON u.id_usuario = a.id_usuario
                        JOIN rol r ON r.id_rol = u.rol_id
            WHERE c.id_certificado = :id_certificado
                            AND u.estado = 'Activo'
              AND LOWER(TRANSLATE(r.nombre, 'ÁÉÍÓÚáéíóú', 'AEIOUaeiou'))
                  IN ('comite', 'comite de certificacion')
            FOR UPDATE OF c, a;
        """), {"id_certificado": str(id_certificado)})
        asignacion = resultado.mappings().first()
        if not asignacion:
            raise HTTPException(
                status_code=409,
                detail="El certificado no tiene una asignación de líder activa.",
            )
        estado_actual = str(asignacion["estado_certificado"]).strip().upper()
        if refirmar and estado_actual != ESTADO_VIGENTE:
            raise HTTPException(status_code=409, detail="Solo se puede volver a firmar un certificado vigente.")
        if not refirmar and estado_actual != ESTADO_PENDIENTE_FIRMA:
            raise HTTPException(status_code=409, detail="El certificado ya no está pendiente de firma.")
        if str(asignacion["id_lider"]) != str(usuario.get("id_usuario")):
            raise HTTPException(
                status_code=403,
                detail="Solo el líder del Comité asignado a este certificado puede firmarlo.",
            )

        certificado = await self._obtener(id_certificado)
        if refirmar and not certificado_esta_vigente(certificado):
            raise HTTPException(status_code=409, detail="Solo se puede volver a firmar un certificado vigente.")
        fecha_emision = (certificado.get("fecha_emision") if refirmar else None) or date.today()
        datos_pdf = {
            **certificado,
            "estado_certificado": ESTADO_VIGENTE,
            "fecha_emision": fecha_emision,
            "nombre_firmante": asignacion["nombre_lider"],
        }
        pdf_borrador = generar_pdf_certificado(datos_pdf, modo="firma")
        try:
            pdf_firmado, huella_pdf, huella_certificado = await asyncio.to_thread(
                firmar_pdf_pades,
                pdf_borrador,
                asignacion["id_lider"],
                asignacion["correo_lider"],
            )
        except FirmaPadesError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        directorio = Path(settings.CERTIFICADOS_STORAGE_DIR).expanduser().resolve()
        directorio.mkdir(parents=True, exist_ok=True)
        archivo_final = directorio / f"{id_certificado}.pdf"
        descriptor, archivo_temporal = tempfile.mkstemp(
            prefix=f"{id_certificado}-", suffix=".pdf.tmp", dir=directorio
        )
        # Al re-firmar ya existe un PDF válido: si algo falla se restaura.
        pdf_anterior = archivo_final.read_bytes() if refirmar and archivo_final.exists() else None
        try:
            with os.fdopen(descriptor, "wb") as archivo:
                archivo.write(pdf_firmado)
                archivo.flush()
                os.fsync(archivo.fileno())
            os.replace(archivo_temporal, archivo_final)
            # Copia en la base compartida (misma transacción que el UPDATE).
            await almacen_archivos.guardar(
                clave_pdf_firmado(id_certificado), pdf_firmado, db=self.db, disco=archivo_final,
                content_type="application/pdf", nombre=f"{id_certificado}.pdf", usuario=usuario,
            )
            await self.db.execute(text("""
                UPDATE certificado
                SET estado_certificado = :estado,
                    fecha_emision = :fecha_emision,
                    id_firmante = :id_firmante,
                    huella_firmante = :huella_firmante,
                    huella_pdf = :huella_pdf,
                    codigo_hash = COALESCE(codigo_hash, :codigo_hash),
                    url_certificado = :url_certificado,
                    -- 30/11/2026: firmado y vigente = visible en la consulta
                    -- pública. Se puede retirar del portal con CER-022.
                    -- Al re-firmar se respeta si estaba retirado del portal.
                    publico_certificado = CASE WHEN :refirmar THEN publico_certificado ELSE TRUE END
                WHERE id_certificado = :id_certificado;
            """), {
                "estado": ESTADO_VIGENTE,
                "fecha_emision": fecha_emision,
                "refirmar": refirmar,
                "id_firmante": str(asignacion["id_lider"]),
                "huella_firmante": huella_certificado,
                "huella_pdf": huella_pdf,
                "codigo_hash": hashlib.sha256(
                    str(certificado["codigo_verificacion"]).encode("utf-8")
                ).hexdigest(),
                "url_certificado": f"/certificados/{id_certificado}/pdf",
                "id_certificado": str(id_certificado),
            })
            if firma:
                await FirmaService(self.db).registrar_firma(id_certificado, certificado, firma)
            await self._registrar_historial(
                id_certificado,
                ESTADO_VIGENTE if refirmar else ESTADO_PENDIENTE_FIRMA,
                ESTADO_VIGENTE,
                usuario,
                f"{MOTIVO_REFIRMA}. Huella SHA-256: {huella_pdf}." if refirmar else
                f"Firma digital PAdES aplicada y certificado publicado en la consulta pública. Huella SHA-256: {huella_pdf}.",
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            if pdf_anterior is not None:
                archivo_final.write_bytes(pdf_anterior)
            else:
                archivo_final.unlink(missing_ok=True)
            raise
        finally:
            Path(archivo_temporal).unlink(missing_ok=True)

        return await self._obtener(id_certificado)

    async def _leer_pdf_firmado(self, id_certificado: UUID | str, huella_esperada: str | None) -> bytes:
        archivo = Path(settings.CERTIFICADOS_STORAGE_DIR).expanduser().resolve() / f"{id_certificado}.pdf"
        try:
            # Disco local; si se firmó en otro computador, desde la base compartida.
            contenido = await almacen_archivos.leer(
                clave_pdf_firmado(id_certificado), db=self.db, disco=archivo
            )
        except OSError as exc:
            raise HTTPException(status_code=404, detail="No se encontró el PDF firmado.") from exc
        if contenido is None:
            raise HTTPException(status_code=404, detail="No se encontró el PDF firmado.")
        if not huella_esperada or not hmac.compare_digest(
            hashlib.sha256(contenido).hexdigest(), huella_esperada
        ):
            raise HTTPException(status_code=409, detail="La huella del PDF no coincide; se bloqueó la descarga.")
        return contenido

    async def pdf_firmado(self, id_certificado: UUID, usuario: dict) -> bytes:
        certificado = await self._obtener(id_certificado, usuario)
        if (
            not certificado_esta_vigente(certificado)
            or not certificado.get("id_firmante")
            or not certificado.get("huella_firmante")
        ):
            raise HTTPException(status_code=409, detail="El certificado aún no tiene una firma digital válida.")
        return await self._leer_pdf_firmado(id_certificado, certificado.get("huella_pdf"))

    async def pdf_publico_firmado(self, codigo: str) -> bytes:
        certificado = await self._certificado_publico(codigo)
        if not certificado["firmado"]:
            raise HTTPException(
                status_code=404,
                detail="Este certificado no tiene un PDF con firma digital disponible para descarga.",
            )
        return await self._leer_pdf_firmado(certificado["id_certificado"], certificado["huella_pdf"])

    async def _registrar_historial(
        self,
        id_certificado: UUID | str,
        estado_anterior: str | None,
        estado_nuevo: str,
        usuario: dict,
        motivo: str,
    ) -> None:
        await self.db.execute(text("""
            INSERT INTO historial_certificado (
                id_historial, id_certificado, estado_anterior, estado_nuevo,
                motivo, id_usuario, fecha
            ) VALUES (
                :id_historial, :id_certificado, :estado_anterior, :estado_nuevo,
                :motivo, :id_usuario, CURRENT_TIMESTAMP
            );
        """), {
            "id_historial": str(uuid4()),
            "id_certificado": str(id_certificado),
            "estado_anterior": estado_anterior,
            "estado_nuevo": estado_nuevo,
            "motivo": motivo,
            "id_usuario": str(usuario.get("id_usuario")),
        })

    async def cambiar_estado(
        self,
        id_certificado: UUID,
        estado_nuevo: str,
        motivo: str,
        usuario: dict,
    ) -> dict:
        resultado = await self.db.execute(text("""
                         SELECT TRIM(estado_certificado) AS estado_certificado, fecha_vencimiento, url_certificado,
                             id_firmante, huella_firmante, codigo_hash, huella_pdf
            FROM certificado
            WHERE id_certificado = :id_certificado
            FOR UPDATE;
        """), {"id_certificado": str(id_certificado)})
        certificado = resultado.mappings().first()
        if not certificado:
            raise HTTPException(status_code=404, detail="Certificado no encontrado.")
        estado_anterior = str(certificado["estado_certificado"])
        if estado_nuevo == ESTADO_VIGENTE and (
            not certificado["fecha_vencimiento"]
            or certificado["fecha_vencimiento"] < date.today()
        ):
            raise HTTPException(
                status_code=409,
                detail="No se puede reactivar un certificado vencido; debe renovarse.",
            )
        validar_transicion(estado_anterior, estado_nuevo)
        await self.db.execute(text("""
            UPDATE certificado
            SET estado_certificado = :estado,
                fecha_revocacion = CASE
                    WHEN :estado = 'CANCELADO' THEN CURRENT_TIMESTAMP
                    WHEN :estado = 'VIGENTE' THEN NULL
                    ELSE fecha_revocacion
                END,
                publico_certificado = CASE
                    WHEN :estado <> 'VIGENTE' THEN FALSE
                    ELSE publico_certificado
                END
            WHERE id_certificado = :id_certificado;
        """), {"estado": estado_nuevo, "id_certificado": str(id_certificado)})
        await self._registrar_historial(id_certificado, estado_anterior, estado_nuevo, usuario, motivo)
        await self.db.commit()
        return await self._obtener(id_certificado)

    async def registrar_motivo_cancelacion(
        self,
        id_certificado: UUID,
        motivo: str,
        usuario: dict,
    ) -> dict:
        certificado = await self._obtener(id_certificado)
        estado = str(certificado["estado_certificado"])
        await self._registrar_historial(
            id_certificado,
            estado,
            estado,
            usuario,
            f"Motivo de cancelación registrado: {motivo}",
        )
        await self.db.commit()
        return {"registrado": True, "id_certificado": str(id_certificado)}

    async def registrar_motivo_suspension(
        self,
        id_certificado: UUID,
        motivo: str,
        usuario: dict,
    ) -> dict:
        certificado = await self._obtener(id_certificado)
        estado = str(certificado["estado_certificado"])
        if not certificado_esta_vigente(certificado):
            raise HTTPException(
                status_code=409,
                detail="Solo se puede registrar el motivo de suspensión de un certificado vigente.",
            )
        await self._registrar_historial(
            id_certificado,
            estado,
            estado,
            usuario,
            f"Motivo de suspensión registrado: {motivo}",
        )
        await self.db.commit()
        return {"registrado": True, "id_certificado": str(id_certificado)}

    async def cambiar_publicacion(self, id_certificado: UUID, publicar: bool, usuario: dict) -> dict:
        resultado = await self.db.execute(text("""
            SELECT TRIM(estado_certificado) AS estado_certificado, fecha_vencimiento, url_certificado,
                   id_firmante, huella_firmante, codigo_hash, huella_pdf
            FROM certificado
            WHERE id_certificado = :id_certificado
            FOR UPDATE;
        """), {"id_certificado": str(id_certificado)})
        certificado = resultado.mappings().first()
        if not certificado:
            raise HTTPException(status_code=404, detail="Certificado no encontrado.")
        if publicar and not certificado_esta_vigente(certificado):
            raise HTTPException(status_code=409, detail="Solo se puede publicar un certificado vigente.")
        if publicar and not certificado.get("url_certificado"):
            raise HTTPException(
                status_code=409,
                detail="No se puede publicar sin el archivo oficial firmado registrado.",
            )
        if publicar and (
            not certificado.get("id_firmante")
            or not certificado.get("huella_firmante")
            or not certificado.get("codigo_hash")
            or not certificado.get("huella_pdf")
        ):
            raise HTTPException(
                status_code=409,
                detail="No se puede publicar un certificado sin firma digital PAdES registrada.",
            )
        if publicar:
            await self._leer_pdf_firmado(id_certificado, certificado.get("huella_pdf"))
        await self.db.execute(text("""
            UPDATE certificado
            SET publico_certificado = :publicar
            WHERE id_certificado = :id_certificado;
        """), {"publicar": publicar, "id_certificado": str(id_certificado)})
        estado = str(certificado["estado_certificado"])
        accion = "publicado" if publicar else "retirado del portal público"
        await self._registrar_historial(
            id_certificado, estado, estado, usuario, f"Certificado {accion}."
        )
        await self.db.commit()
        return await self._obtener(id_certificado)

    async def historial(self, id_certificado: UUID, usuario: dict) -> list[dict]:
        await self._obtener(id_certificado, usuario)
        if es_usuario_publico(usuario):
            resultado = await self.db.execute(text("""
                SELECT h.estado_nuevo, h.fecha
                FROM historial_certificado h
                WHERE h.id_certificado = :id_certificado
                ORDER BY h.fecha DESC;
            """), {"id_certificado": str(id_certificado)})
            return [dict(fila) for fila in resultado.mappings().all()]
        resultado = await self.db.execute(text("""
            SELECT h.estado_anterior, h.estado_nuevo, h.motivo, h.fecha,
                   u.nombre AS usuario
            FROM historial_certificado h
            LEFT JOIN usuario u ON u.id_usuario = h.id_usuario
            WHERE h.id_certificado = :id_certificado
            ORDER BY h.fecha DESC;
        """), {"id_certificado": str(id_certificado)})
        return [dict(fila) for fila in resultado.mappings().all()]

    async def _certificado_publico(self, codigo: str) -> dict:
        """
        Certificado vigente y publicado en el portal que corresponde a `codigo`.

        El código se compara sin distinguir mayúsculas, espacios ni guiones (el
        mismo criterio de `/api/consultas-publicas/validar`), para que el código
        copiado del PDF se encuentre. Solo se publican certificados firmados por
        el líder del comité (firma PAdES).
        """
        codigo_normalizado = re.sub(r"[^A-Z0-9]", "", (codigo or "").upper())
        fila = None
        if codigo_normalizado:
            resultado = await self.db.execute(text("""
                SELECT
                    c.id_certificado, c.codigo_verificacion,
                    TRIM(c.estado_certificado) AS estado_certificado, c.fecha_emision,
                    c.fecha_vencimiento, c.huella_pdf,
                    c.huella_firmante AS huella_certificado,
                    (c.id_firmante IS NOT NULL AND c.huella_firmante IS NOT NULL
                     AND c.codigo_hash IS NOT NULL AND c.huella_pdf IS NOT NULL) AS firmado,
                    firmante.nombre AS firmante, e.nombre AS empresa,
                    e.nit, e.estado AS estado_empresa,
                    n.codigo AS norma_codigo, n.nombre AS norma,
                    n.version AS norma_version
                FROM certificado c
                JOIN solicitud s
                  ON s.id_solicitud = c.id_solicitud
                  OR s.id_certificado = c.id_certificado
                JOIN empresa e ON e.id_empresa = s.id_empresa
                LEFT JOIN norma n ON n.id_norma = s.id_norma
                LEFT JOIN usuario firmante ON firmante.id_usuario = c.id_firmante
                WHERE regexp_replace(UPPER(COALESCE(c.codigo_verificacion, '')), '[^A-Z0-9]', '', 'g') = :codigo
                  AND c.publico_certificado IS TRUE
                  AND c.id_firmante IS NOT NULL
                  AND c.huella_firmante IS NOT NULL
                  AND c.codigo_hash IS NOT NULL
                  AND c.huella_pdf IS NOT NULL
                  AND TRIM(UPPER(c.estado_certificado)) = 'VIGENTE'
                  AND c.fecha_vencimiento >= CURRENT_DATE
                ORDER BY c.fecha_emision DESC NULLS LAST
                LIMIT 1;
            """), {"codigo": codigo_normalizado})
            fila = resultado.mappings().first()
        if not fila:
            raise HTTPException(
                status_code=404,
                detail=(
                    "Certificado público no encontrado: el código no corresponde a un "
                    "certificado vigente y firmado publicado en el portal. Si el certificado "
                    "se emitió hace poco, puede estar pendiente de la firma del líder del comité."
                ),
            )
        certificado = dict(fila)
        estado_empresa = str(certificado.get("estado_empresa") or "Activa").strip()
        if estado_empresa.lower() != "activa":
            raise HTTPException(
                status_code=404,
                detail=(
                    f"La empresa titular figura como {estado_empresa.lower()} en CertiSENA: "
                    "el certificado no está vigente."
                ),
            )
        certificado["firmado"] = bool(certificado.get("firmado"))
        return certificado

    async def publico(self, codigo: str) -> dict:
        certificado = await self._certificado_publico(codigo)
        certificado.pop("id_certificado", None)
        certificado.pop("estado_empresa", None)
        return certificado

    async def metricas(self) -> dict:
        resultado = await self.db.execute(text(f"""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (
                    WHERE TRIM(UPPER(estado_certificado)) = 'VIGENTE'
                      AND fecha_vencimiento >= CURRENT_DATE
                ) AS vigentes,
                COUNT(*) FILTER (WHERE TRIM(UPPER(estado_certificado)) = 'SUSPENDIDO') AS suspendidos,
                COUNT(*) FILTER (WHERE TRIM(UPPER(estado_certificado)) = 'CANCELADO') AS cancelados,
                COUNT(*) FILTER (
                    WHERE {CRITERIO_PUBLICO}
                ) AS publicados,
                COUNT(*) FILTER (
                    WHERE fecha_vencimiento BETWEEN CURRENT_DATE AND CURRENT_DATE + INTERVAL '30 days'
                      AND TRIM(UPPER(estado_certificado)) = 'VIGENTE'
                ) AS proximos_a_vencer
            FROM certificado;
        """))
        return dict(resultado.mappings().one())

    async def metricas_publicas(self) -> dict:
        resultado = await self.db.execute(text(f"""
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (
                       WHERE fecha_vencimiento <= CURRENT_DATE + INTERVAL '30 days'
                   ) AS proximos_a_vencer
            FROM certificado
            WHERE {CRITERIO_PUBLICO};
        """))
        metricas = resultado.mappings().one()
        total = metricas["total"]
        return {
            "total": total,
            "vigentes": total,
            "publicados": total,
            "proximos_a_vencer": metricas["proximos_a_vencer"],
        }

    async def _correo_empresa(self, id_certificado: UUID) -> str | None:
        resultado = await self.db.execute(text("""
            SELECT e.correo
            FROM certificado c
            JOIN solicitud s ON s.id_solicitud = c.id_solicitud
            JOIN empresa e ON e.id_empresa = s.id_empresa
            WHERE c.id_certificado = :id_certificado;
        """), {"id_certificado": str(id_certificado)})
        fila = resultado.mappings().first()
        return fila["correo"] if fila else None

    async def alertas_vencimiento(self, dias: int, usuario: dict) -> list[dict]:
        params: dict = {"dias": dias}
        filtro_empresa = ""
        if es_usuario_empresa(usuario):
            empresas = await self._empresas_del_usuario(usuario)
            if not empresas:
                return []
            filtro_empresa = " AND s.id_empresa IN (" + ", ".join(
                f":empresa_{i}" for i in range(len(empresas))
            ) + ")"
            params.update({f"empresa_{i}": empresa for i, empresa in enumerate(empresas)})
        resultado = await self.db.execute(text("""
            SELECT c.id_certificado, c.codigo_verificacion, c.fecha_vencimiento,
                   e.nombre AS empresa, e.nit
            FROM certificado c
            JOIN solicitud s ON s.id_solicitud = c.id_solicitud
            JOIN empresa e ON e.id_empresa = s.id_empresa
            WHERE TRIM(UPPER(c.estado_certificado)) = 'VIGENTE'
              AND c.fecha_vencimiento BETWEEN CURRENT_DATE
                  AND CURRENT_DATE + (:dias * INTERVAL '1 day')
        """ + filtro_empresa + """
            ORDER BY c.fecha_vencimiento;
        """), params)
        return [dict(fila) for fila in resultado.mappings().all()]

    async def empresas_oficiales(self) -> list[dict]:
        resultado = await self.db.execute(text("""
            SELECT DISTINCT ON (e.id_empresa)
                   e.nombre AS empresa, e.nit, e.ciudad,
                   n.codigo AS norma_codigo, c.fecha_emision,
                   c.fecha_vencimiento, c.codigo_verificacion
            FROM certificado c
            JOIN solicitud s ON s.id_solicitud = c.id_solicitud
            JOIN empresa e ON e.id_empresa = s.id_empresa
            LEFT JOIN norma n ON n.id_norma = s.id_norma
            WHERE TRIM(UPPER(c.estado_certificado)) = 'VIGENTE'
                            AND c.fecha_vencimiento >= CURRENT_DATE
            ORDER BY e.id_empresa, c.fecha_emision DESC NULLS LAST;
        """))
        return [dict(fila) for fila in resultado.mappings().all()]

    async def reenviar(self, id_certificado: UUID, usuario: dict) -> dict:
        from pathlib import Path
        from tempfile import NamedTemporaryFile

        from fastapi_mail import FastMail, MessageSchema, MessageType

        from core.config import settings
        from core.mail import conf
        certificado = await self._obtener(id_certificado, usuario)
        correo = await self._correo_empresa(id_certificado)
        if not certificado_esta_vigente(certificado):
            raise HTTPException(status_code=409, detail="Solo se puede reenviar un certificado vigente.")
        if not correo:
            raise HTTPException(status_code=422, detail="La empresa no tiene correo registrado.")
        if not settings.MAIL_SERVER or not settings.MAIL_FROM:
            raise HTTPException(status_code=503, detail="El servicio de correo no está configurado.")

        archivo = None
        try:
            with NamedTemporaryFile(suffix=".pdf", delete=False) as temporal:
                temporal.write(await self.pdf_firmado(id_certificado, usuario))
                archivo = Path(temporal.name)
            mensaje = MessageSchema(
                subject=f"Certificado firmado {certificado['codigo_verificacion']} - CertiSENA",
                recipients=[correo],
                body=(
                    f"Se adjunta el certificado de {certificado['empresa']}, firmado digitalmente "
                    f"por {certificado.get('nombre_firmante') or 'el líder asignado del Comité'}. "
                    f"Código de verificación: {certificado['codigo_verificacion']}."
                ),
                subtype=MessageType.plain,
                attachments=[{
                    "file": str(archivo),
                    "headers": {"Content-Disposition": f'attachment; filename="{certificado["codigo_verificacion"]}.pdf"'},
                    "mime_type": "application",
                    "mime_subtype": "pdf",
                }],
            )
            await FastMail(conf).send_message(mensaje)
        finally:
            if archivo:
                archivo.unlink(missing_ok=True)
        return {"enviado": True}

    async def notificar_vencimiento(self, id_certificado: UUID, dias: int, usuario: dict) -> dict:
        from fastapi_mail import FastMail, MessageSchema, MessageType

        from core.config import settings
        from core.mail import conf

        certificado = await self._obtener(id_certificado, usuario)
        correo = await self._correo_empresa(id_certificado)
        vencimiento = certificado["fecha_vencimiento"]
        if (
            str(certificado["estado_certificado"]).strip().upper() != ESTADO_VIGENTE
            or not vencimiento
            or vencimiento < date.today()
            or vencimiento > date.today() + timedelta(days=dias)
        ):
            raise HTTPException(status_code=409, detail="El certificado no vence dentro del periodo indicado.")
        if not correo:
            raise HTTPException(status_code=422, detail="La empresa no tiene correo registrado.")
        if not settings.MAIL_SERVER or not settings.MAIL_FROM:
            raise HTTPException(status_code=503, detail="El servicio de correo no está configurado.")

        mensaje = MessageSchema(
            subject=f"Próximo vencimiento de certificado {certificado['codigo_verificacion']}",
            recipients=[correo],
            body=(
                f"El certificado {certificado['codigo_verificacion']} de {certificado['empresa']} "
                f"vence el {vencimiento}. Comuníquese con CertiSENA para iniciar su renovación."
            ),
            subtype=MessageType.plain,
        )
        await FastMail(conf).send_message(mensaje)
        return {"enviado": True}

    async def registros_exportacion(self) -> list[dict]:
        resultado = await self.db.execute(text("""
            SELECT c.codigo_verificacion, c.fecha_emision, c.fecha_vencimiento,
                   TRIM(c.estado_certificado) AS estado_certificado, c.publico_certificado, s.numero_radicado,
                   e.nombre AS empresa, e.nit, n.codigo AS norma_codigo
            FROM certificado c
            JOIN solicitud s ON s.id_solicitud = c.id_solicitud
            JOIN empresa e ON e.id_empresa = s.id_empresa
            LEFT JOIN norma n ON n.id_norma = s.id_norma
            ORDER BY e.nombre, c.fecha_emision DESC NULLS LAST;
        """))
        return [dict(fila) for fila in resultado.mappings().all()]