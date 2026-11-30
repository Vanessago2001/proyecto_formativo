"""
Utilidades de texto para los PDF y generador simple de etiqueta y valor.

Desde el 30/11/2026 todos los PDF usan el diseño de la constancia pública
(core/pdf_institucional.py); construir_pdf solo adapta la firma antigua.
"""

from datetime import date, datetime

# Medidas de la página Carta en puntos PostScript (1 pt = 1/72").
ANCHO_PAGINA = 612
ALTO_PAGINA = 792

MARGEN_IZQUIERDO = 56
MARGEN_SUPERIOR = 56

INTERLINEADO = 16
ANCHO_MAXIMO_LINEA = 88  # caracteres por línea antes de partir el texto

# Puntuación tipográfica frecuente que Latin-1 no cubre. Sin esto, un guion
# largo copiado desde Word acabaría impreso como "?".
EQUIVALENCIAS = {
    "—": "-",   # raya
    "–": "-",   # semiraya
    "‐": "-",
    "‑": "-",
    "‘": "'",   # comillas simples tipográficas
    "’": "'",
    "“": '"',   # comillas dobles tipográficas
    "”": '"',
    "…": "...",
    " ": " ",   # espacio duro
    "•": "-",   # viñeta
    "€": "EUR",
}


def escapar(texto: str) -> str:
    """Escapa los caracteres reservados de una cadena literal PDF."""
    return texto.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def a_latin1(texto: str) -> str:
    """
    Las fuentes base del PDF usan WinAnsi (Latin-1).

    Las tildes y la eñe sí están cubiertas. Lo que queda fuera se traduce a
    su equivalente ASCII, y solo en último caso se reemplaza, para que el
    archivo nunca quede corrupto.
    """
    for original, sustituto in EQUIVALENCIAS.items():
        texto = texto.replace(original, sustituto)

    return texto.encode("latin-1", errors="replace").decode("latin-1")


def partir(texto: str, ancho: int = ANCHO_MAXIMO_LINEA) -> list[str]:
    """Parte un texto largo en varias líneas sin cortar palabras."""
    palabras = texto.split()
    if not palabras:
        return [""]

    lineas: list[str] = []
    actual = palabras[0]

    for palabra in palabras[1:]:
        if len(actual) + 1 + len(palabra) <= ancho:
            actual = f"{actual} {palabra}"
        else:
            lineas.append(actual)
            actual = palabra

    lineas.append(actual)
    return lineas


def formatear_valor(valor) -> str:
    """Vuelve legible cualquier valor que se quiera imprimir."""
    if valor is None or valor == "":
        return "No registrado"
    if isinstance(valor, bool):
        return "Si" if valor else "No"
    if isinstance(valor, datetime):
        return valor.strftime("%d/%m/%Y %H:%M")
    if isinstance(valor, date):
        return valor.strftime("%d/%m/%Y")
    return str(valor)


def construir_pdf(
    titulo: str,
    subtitulo: str,
    campos: list[tuple[str, object]],
    pie: str = "Documento generado automaticamente por el sistema CertiSENA.",
) -> bytes:
    """
    PDF de etiqueta y valor con el diseño institucional de la constancia
    pública (franja verde, logo del SENA, pie con fecha y página).

    Se mantiene esta firma para los llamadores antiguos; los documentos nuevos
    deben usar core.pdf_institucional.construir_pdf_institucional, que admite
    secciones, recuadro de estado y bloques destacados.
    """
    # Import local: core.pdf_institucional importa formatear_valor de aquí.
    from core.pdf_institucional import construir_pdf_institucional

    return construir_pdf_institucional(
        titulo=titulo,
        subtitulo=subtitulo,
        secciones=[("", campos)],
        nota=pie,
    )
