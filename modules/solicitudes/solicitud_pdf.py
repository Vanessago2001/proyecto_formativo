"""
M5 — GESTIÓN DE SOLICITUDES
Generación del PDF de la solicitud (SOL-007).

El documento sale de la aplicación y puede acabar en manos de terceros, así
que muestra nombres legibles (empresa con su NIT, norma con su código) y no
los identificadores internos de la base de datos.

El diseño (el de la constancia pública) vive en `core/pdf_institucional.py`.
"""

from core.pdf_institucional import bloque_destacado, construir_pdf_institucional


def _empresa(solicitud: dict) -> str:
    """Nombre y NIT de la empresa titular, no su identificador interno."""
    nombre = solicitud.get("empresa_nombre")
    nit = solicitud.get("empresa_nit")

    if nombre and nit:
        return f"{nombre} (NIT {nit})"

    return nombre or "No registrada"


def _norma(solicitud: dict) -> str:
    """Código, nombre y versión de la norma solicitada."""
    partes = [
        solicitud.get("norma_codigo"),
        solicitud.get("norma_nombre"),
        solicitud.get("norma_version"),
    ]
    legible = " ".join(str(p) for p in partes if p)

    return legible or "No registrada"


def generar_pdf_solicitud(solicitud: dict, extra: list[tuple[str, object]] | None = None) -> bytes:
    """
    Devuelve el PDF de la solicitud como bytes listos para descargar, con el
    diseño institucional de la constancia pública.

    `extra` lo usa SOL-057 (imprimir la solicitud completa) para añadir al
    final lo que aportan los bloques siguientes: historial y observaciones.
    """
    datos = [
        ("Radicado", solicitud.get("numero_radicado") or "Sin radicar (borrador)"),
        ("Estado", solicitud.get("estado")),
        ("Empresa titular", _empresa(solicitud)),
        ("Alcance de certificación", solicitud.get("alcance_certificacion")),
        ("Número de empleados", solicitud.get("numero_empleados")),
        ("Número de sedes", solicitud.get("numero_sedes")),
        ("Persona de contacto", solicitud.get("persona_contacto")),
        ("Observaciones", solicitud.get("observaciones")),
    ]
    fechas = [
        ("Fecha de creación", solicitud.get("fecha_creacion")),
        ("Fecha de radicación", solicitud.get("fecha_radicacion")),
        ("Fecha de cancelación", solicitud.get("fecha_cancelacion")),
        ("Motivo de cancelación", solicitud.get("motivo_cancelacion")),
    ]
    secciones = [
        ("DATOS DE LA SOLICITUD", datos),
        ("", bloque_destacado("Norma ISO solicitada", _norma(solicitud))),
        ("FECHAS DEL TRÁMITE", fechas),
    ]
    if extra:
        secciones.append(("HISTORIAL Y OBSERVACIONES", list(extra)))

    return construir_pdf_institucional(
        titulo="Solicitud de certificación",
        subtitulo=_empresa(solicitud),
        chip=("Estado de la solicitud", solicitud.get("estado") or "Sin estado"),
        secciones=secciones,
        nota="Documento generado automáticamente por CertiSENA a partir de la solicitud registrada.",
        nombre_archivo=f"solicitud-{solicitud.get('numero_radicado') or 'borrador'}.pdf",
    )
