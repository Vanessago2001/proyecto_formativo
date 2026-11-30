"""PDF del certificado con el diseño institucional de la constancia pública."""

from core.pdf_institucional import bloque_destacado, construir_pdf_institucional

ESTADOS_LEGIBLES = {
    "PENDIENTE_FIRMA": "Pendiente de firma",
    "VIGENTE": "Vigente",
    "SUSPENDIDO": "Suspendido",
    "CANCELADO": "Cancelado",
    "REVOCADO": "Revocado",
    "VENCIDO": "Vencido",
}


def _norma(certificado: dict) -> str:
    return " ".join(filter(None, (
        certificado.get("norma_codigo"),
        certificado.get("norma"),
        certificado.get("norma_version"),
    ))) or "Sin norma registrada"


def generar_pdf_certificado(certificado: dict, modo: str = "consulta") -> bytes:
    estado = str(certificado.get("estado_certificado") or "").strip().upper()
    pendiente_firma = estado == "PENDIENTE_FIRMA"
    if modo == "firma" and pendiente_firma:
        raise ValueError("El PDF destinado a firma debe tener los datos de emisión preparados.")
    if pendiente_firma:
        titulo = "BORRADOR DE CERTIFICADO - PENDIENTE DE FIRMA"
        pie = "Borrador sin firma digital. No constituye un certificado oficial."
    elif modo == "firma":
        titulo = "CERTIFICADO DE CONFORMIDAD"
        pie = "Documento firmado digitalmente por el líder asignado del Comité."
    else:
        titulo = "COPIA DE CONSULTA - FIRMA DIGITAL NO VALIDADA"
        pie = "Copia generada por CertiSENA. La firma digital no ha sido validada por esta aplicación."

    empresa = str(certificado.get("empresa") or "CertiSENA")
    nit = certificado.get("nit")
    campos = [
        ("Código de verificación", certificado.get("codigo_verificacion")),
        ("Radicado", certificado.get("numero_radicado")),
        ("Empresa titular", certificado.get("empresa")),
        ("NIT", nit),
        ("Fecha de emisión", certificado.get("fecha_emision")),
        ("Fecha de vencimiento", certificado.get("fecha_vencimiento")),
        ("Estado", ESTADOS_LEGIBLES.get(estado, certificado.get("estado_certificado"))),
    ]
    if modo == "firma":
        campos.append(("Firmado por", certificado.get("nombre_firmante")))

    return construir_pdf_institucional(
        titulo=titulo,
        subtitulo=f"{empresa} · NIT {nit}" if nit else empresa,
        chip=("Estado del certificado", ESTADOS_LEGIBLES.get(estado, estado.title() or "Sin estado")),
        secciones=[("DATOS DEL CERTIFICADO", campos)],
        elementos_extra=[("", bloque_destacado("Norma bajo la cual se otorga la certificación", _norma(certificado)))],
        nota=pie,
        nombre_archivo=f"{certificado.get('codigo_verificacion') or 'certificado'}.pdf",
    )
