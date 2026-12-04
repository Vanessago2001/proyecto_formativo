"""Endpoints de la calificación de visitas (auditor califica, Comité consulta)."""

from uuid import UUID

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.security import get_current_user
from modules.auth.dependencies import require_auditor_aprobado
from modules.calificacion_visitas.calificacion_service import CalificacionVisitaService
from modules.calificacion_visitas.evaluacion_excel import TAMANO_MAXIMO_BYTES

# Solo el auditor ya aprobado califica visitas (ver require_auditor_aprobado).
router = APIRouter(
    prefix="/calificacion-visitas",
    tags=["Calificación de visitas"],
    dependencies=[Depends(require_auditor_aprobado)],
)


@router.get("/mias")
async def mis_calificaciones(
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Calificaciones que el auditor autenticado ya registró (para pintar el botón)."""
    return await CalificacionVisitaService(db).mis_calificaciones(current_user)


@router.put("/programacion/{id_programacion}")
async def guardar_calificacion(
    id_programacion: UUID,
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Guarda DEFINITIVAMENTE la evaluación (1 a 100 %), los comentarios y la matriz,
    y con eso finaliza la auditoría (no hay borrador ni edición posterior).

    multipart/form-data: calificacion, comentario_visita, situaciones_encontradas,
    oportunidades_mejora y archivo (matriz en Excel .xlsx/.xls, máx. 10 MB).
    La matriz es obligatoria si el auditor aún no la ha subido para esa visita;
    si ya la subió, un archivo nuevo la reemplaza. También acepta JSON (sin archivo).
    """
    from modules.calificacion_visitas.finalizacion_service import FinalizacionVisitaService

    datos, nombre, contenido = await _leer_formulario(request)
    return await FinalizacionVisitaService(db).guardar_definitiva(
        id_programacion, current_user, datos, nombre, contenido
    )


async def _leer_formulario(request: Request) -> tuple[dict, str | None, bytes | None]:
    tipo = (request.headers.get("content-type") or "").lower()
    if tipo.startswith("multipart/form-data"):
        try:
            formulario = await request.form()
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="No se pudo leer el formulario de la calificación. Vuelve a intentarlo.",
            )
        datos = {clave: valor for clave, valor in formulario.items() if isinstance(valor, str)}
        archivo = formulario.get("archivo")
        if archivo is None or isinstance(archivo, str) or not getattr(archivo, "filename", ""):
            return datos, None, None
        # Un byte más del máximo basta para detectar el exceso sin cargarlo todo.
        return datos, archivo.filename, await archivo.read(TAMANO_MAXIMO_BYTES + 1)
    try:
        datos = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="El cuerpo de la calificación no es válido.",
        )
    return (datos if isinstance(datos, dict) else {}), None, None


@router.get("/expediente/{id_solicitud}")
async def calificaciones_del_expediente(
    id_solicitud: UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Calificaciones de todo el equipo auditor del expediente (Comité y Coordinador)."""
    return await CalificacionVisitaService(db).calificaciones_expediente(id_solicitud, current_user)


@router.get("/expediente/{id_solicitud}/visita/{id_programacion}/excel/{id_auditor}")
async def descargar_excel_evaluacion(
    id_solicitud: UUID,
    id_programacion: UUID,
    id_auditor: UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Excel de la evaluación de la visita (Comité y Coordinador, con imparcialidad)."""
    contenido, nombre, tipo = await CalificacionVisitaService(db).descargar_excel(
        id_solicitud, id_programacion, id_auditor, current_user
    )
    ascii_nombre = nombre.encode("ascii", "ignore").decode() or "evaluacion_visita"
    return Response(
        content=contenido,
        media_type=tipo,
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_nombre}\"; filename*=UTF-8''{quote(nombre)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )
