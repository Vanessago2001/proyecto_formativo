"""
Extrae el texto visible de un PDF para las pruebas, sin dependencias extra.

Sirve para los PDF de reportlab (flujos ASCII85 + Flate) y para los armados a
mano (flujos sin comprimir). Junta las cadenas de los operadores Tj/TJ de cada
bloque de texto y las decodifica en cp1252, que es la codificación WinAnsi de
las fuentes estándar.
"""

import base64
import re
import zlib

_FLUJO = re.compile(rb"obj\s*<<(.*?)>>\s*stream\r?\n(.*?)\s*endstream", re.S)
_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}


def _decodificar_flujo(diccionario: bytes, datos: bytes) -> bytes:
    if b"/ASCII85Decode" in diccionario:
        texto = datos.strip()
        if texto.endswith(b"~>"):
            texto = texto[:-2]
        if texto.startswith(b"<~"):
            texto = texto[2:]
        datos = base64.a85decode(texto)
    if b"/FlateDecode" in diccionario:
        datos = zlib.decompress(datos)
    return datos


def _literales(contenido: bytes) -> list[bytes]:
    """Cadenas (...) de un flujo de contenido, respetando escapes y paréntesis."""
    salida, i, n = [], 0, len(contenido)
    while i < n:
        if contenido[i:i + 1] != b"(":
            i += 1
            continue
        i += 1
        nivel, actual = 1, bytearray()
        while i < n and nivel:
            c = contenido[i:i + 1]
            if c == b"\\":
                sig = contenido[i + 1:i + 2]
                if sig in _ESCAPES:
                    actual += _ESCAPES[sig]
                    i += 2
                elif sig.isdigit():
                    octal = re.match(rb"[0-7]{1,3}", contenido[i + 1:i + 4]).group(0)
                    actual.append(int(octal, 8))
                    i += 1 + len(octal)
                else:
                    actual += sig
                    i += 2
                continue
            if c == b"(":
                nivel += 1
            elif c == b")":
                nivel -= 1
                if nivel == 0:
                    i += 1
                    break
            actual += c
            i += 1
        salida.append(bytes(actual))
    return salida


def texto_pdf(pdf: bytes) -> str:
    """Texto de todos los bloques BT...ET del documento, una línea por cadena."""
    lineas = []
    for diccionario, datos in _FLUJO.findall(pdf):
        if b"/Subtype /Image" in diccionario:
            continue
        try:
            contenido = _decodificar_flujo(diccionario, datos)
        except Exception:  # noqa: BLE001 - flujos que no son de texto
            continue
        for bloque in re.findall(rb"BT(.*?)ET", contenido, re.S):
            lineas.extend(l.decode("cp1252", errors="replace") for l in _literales(bloque))
    return "\n".join(lineas)
