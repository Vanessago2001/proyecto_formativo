from uuid import UUID

from reportlab.lib.units import mm
from sqlalchemy import text

from core.pdf_institucional import construir_pdf_institucional, tabla_institucional, texto_institucional

from modules.auditores.auditor_service import AuditorService


class ReporteAuditorService(AuditorService):
    async def reporte_conflictos(self):
        return await self.consultar_empresas_restringidas()

    async def reporte_historial_academico(self, id_usuario: UUID):
        return await self.consultar_historial_academico(id_usuario)

    async def reporte_conflictos_por_auditor(self, id_usuario: UUID):
        return await self.listar_conflictos(id_usuario)

    async def reporte_conflictos_por_auditor_pdf(self, id_usuario: UUID) -> bytes:
        conflictos = await self.listar_conflictos(id_usuario)
        result = await self.db.execute(text("""
            SELECT nombre, correo, tipo_doc, num_doc
            FROM usuario WHERE id_usuario = :id_usuario
        """), {"id_usuario": str(id_usuario)})
        auditor = dict(result.mappings().first() or {})
        identificacion = " ".join(
            str(p) for p in (auditor.get("tipo_doc"), auditor.get("num_doc")) if p
        )
        campos = [
            ("Auditor", auditor.get("nombre")),
            ("Documento", identificacion or None),
            ("Correo", auditor.get("correo")),
            ("Conflictos registrados", len(conflictos)),
        ]
        if conflictos:
            tabla = tabla_institucional(
                ["Empresa", "NIT", "Tipo", "Descripción", "Bloquea", "Estado", "Fecha"],
                [
                    [
                        c.get("empresa"),
                        c.get("nit"),
                        c.get("tipo_conflicto"),
                        c.get("descripcion"),
                        "Sí" if c.get("bloquea_asignacion") else "No",
                        c.get("estado"),
                        c.get("fecha_declaracion"),
                    ]
                    for c in conflictos
                ],
                anchos=[30 * mm, 27 * mm, 20 * mm, 41 * mm, 18 * mm, 18 * mm, 26 * mm],
            )
        else:
            tabla = texto_institucional("No se encontraron conflictos registrados.")
        return construir_pdf_institucional(
            titulo="Reporte de conflictos de interés",
            subtitulo=str(auditor.get("nombre") or "Auditor"),
            secciones=[("DATOS DEL AUDITOR", campos)],
            elementos_extra=[("CONFLICTOS DECLARADOS", tabla)],
            nota="Reporte generado por CertiSENA con los conflictos de interés declarados por el auditor.",
            nombre_archivo="reporte-conflictos.pdf",
        )
