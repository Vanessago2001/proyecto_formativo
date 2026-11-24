"""
Ayudas para armar SQL dinámico sin abrir la puerta a la inyección SQL.

Regla del proyecto: los VALORES que manda el usuario siempre viajan como
parámetros enlazados (`:nombre`). Lo único que puede ir dentro del texto SQL
son nombres de columna, y solo si están en una lista blanca fija escrita en
el código (nunca tomada de la petición).
"""

import re

from fastapi import HTTPException, status

_IDENTIFICADOR = re.compile(r"^[a-z_][a-z0-9_]*$")


def asignaciones_set(cambios: dict, permitidas) -> str:
    """`col1 = :col1, col2 = :col2` para un UPDATE ... SET.

    Cada clave de `cambios` debe estar en `permitidas` (lista blanca fija) y
    ser un identificador simple; si no, responde 400 sin tocar la base.
    """
    permitidas = frozenset(permitidas)
    for campo in cambios:
        if campo not in permitidas or not _IDENTIFICADOR.match(str(campo)):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"El campo '{campo}' no se puede actualizar.",
            )
    return ", ".join(f"{campo} = :{campo}" for campo in cambios)


def escapar_like(valor: str) -> str:
    """Escapa \\, % y _ para usar el texto del usuario en LIKE ... ESCAPE '\\'."""
    return str(valor).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
