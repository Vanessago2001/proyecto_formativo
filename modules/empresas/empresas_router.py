from datetime import date
from typing import Annotated, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db

# Ids de la URL: siguen siendo texto para los servicios, pero con formato UUID
# obligatorio (24/11/2026). Un valor cualquiera responde 422 sin llegar a la base.
_PATRON_UUID = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
IdUUID = Annotated[str, Path(pattern=_PATRON_UUID)]
from core.security import _normalize_role_name, get_current_user, require_role
from modules.aprobaciones.aprobacion_service import AprobacionService, respuesta_permiso_delegado
from modules.empresas import empresas_aprobaciones  # noqa: F401  (registra las acciones REQ)
from modules.permisos_auxiliar.regla_auxiliar import con_aprobacion, delegable
from modules.empresas.documento_empresa_service import (
    ESTADO_APROBADO,
    ESTADO_CORRECCION,
    ESTADO_RECHAZADO,
    TIPOS_DOCUMENTO,
    DocumentoEmpresaService,
)
from modules.empresas.empresas_service import EmpresasService
from modules.empresas.requisitos_empresa import DOCUMENTOS_LEGALES_OBLIGATORIOS, requisitos_empresa

router = APIRouter(prefix="/api/empresas", tags=["Empresas"])


# ============================================================
# ROLES POR PERMISO (hoja "M3 — EMPRESAS" de permisos.xlsx)
# ============================================================
# APR es el administrador. Una cuenta Empresa, además, solo accede a sus
# propias empresas (EmpresasService.exigir_acceso). El Auxiliar no tiene
# permisos propios: cada ruta dice qué código delegado necesita
# (`auxiliar=delegable(...)`; las REQ, `con_aprobacion(...)`).

# EMP-003 consultar, EMP-009 historial, EMP-014/015 documentos, EMP-024/030 sedes
ROLES_CONSULTA = ["admin", "auxiliar", "empresa", "auditor", "comite"]
# EMP-004 buscar / EMP-005 filtrar (la empresa usa /mias). El listado completo
# (con correo y dirección) es para quien gestiona o decide (Coordinador,
# Auxiliar y Comité, según la hoja M3); el auditor recibe solo datos mínimos
# de las empresas de sus auditorías asignadas (retest 13/11).
ROLES_BUSQUEDA = ["admin", "auxiliar", "auditor", "comite"]
# EMP-001/002 empresa, EMP-021/022/025/026 sedes, EMP-027/028 contactos
ROLES_GESTION = ["admin", "auxiliar", "empresa"]
# EMP-023 eliminar sede, EMP-029 eliminar contacto
ROLES_ELIMINACION = ["admin", "empresa"]
# EMP-006 cambiar estado, EMP-007 inactivar
ROLES_ESTADO = ["admin"]
# EMP-008 reactivar: la hace el Coordinador.
ROLES_REACTIVACION = ["admin"]
# EMP-016 validar, EMP-017 rechazar, EMP-018 aprobar, EMP-019 pedir corrección:
# la revisión la hace la administración, nunca la propia empresa.
ROLES_REVISION_DOC = ["admin", "auxiliar"]
# Roles con REQ en esas acciones: piden la acción y un superior la aprueba.
ROLES_CON_APROBACION = ["auxiliar"]


def _requiere_aprobacion(usuario: dict) -> bool:
    return _normalize_role_name(usuario.get("role_name")) in ROLES_CON_APROBACION


async def _solicitar_aprobacion(db, usuario: dict, codigo: str, id_empresa: str, datos: dict) -> JSONResponse:
    """Registra la acción como pendiente (REQ) y responde 202 sin ejecutarla."""
    detalle = await EmpresasService(db).validar_accion(codigo, id_empresa, datos)
    aprobacion = await AprobacionService(db).solicitar(codigo, id_empresa, datos, detalle, usuario)
    # Auxiliar con permiso delegado: la acción ya se ejecutó.
    delegada = respuesta_permiso_delegado(aprobacion)
    if delegada is not None:
        return delegada
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=jsonable_encoder({
            "mensaje": "La acción requiere aprobación de un superior. Quedó registrada como pendiente.",
            "aprobacion": aprobacion,
        }),
    )


def _validar_solo_letras_espacios(valor: str, campo: str) -> str:
    if not any(caracter.isalpha() for caracter in valor) or not all(
        caracter.isalpha() or caracter == " " for caracter in valor
    ):
        raise ValueError(f"{campo} solo puede contener letras y espacios.")
    return valor


def _validar_solo_digitos(valor: str, campo: str) -> str:
    if not valor or not all("0" <= caracter <= "9" for caracter in valor):
        raise ValueError(f"{campo} solo puede contener números.")
    return valor


class EmpresaCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    # Los limites son los de las columnas de la tabla `empresa`: sin ellos un
    # valor mas largo llegaba al INSERT y la base respondia con un 500.
    nombre: str = Field(..., min_length=1, max_length=70)
    nit: str = Field(..., min_length=1, max_length=40)
    ciudad: str = Field(..., min_length=1, max_length=30)
    direccion: str = Field(..., min_length=1, max_length=140)
    correo: EmailStr = Field(..., max_length=100)

    @field_validator("nombre")
    @classmethod
    def validar_nombre_empresa(cls, valor: str) -> str:
        return _validar_solo_letras_espacios(valor, "El nombre o razón social")

    @field_validator("nit")
    @classmethod
    def validar_nit(cls, valor: str) -> str:
        return _validar_solo_digitos(valor, "El NIT")

    @field_validator("ciudad")
    @classmethod
    def validar_ciudad(cls, valor: str) -> str:
        return _validar_solo_letras_espacios(valor, "La ciudad")


class EmpresaUpdate(EmpresaCreate):
    """Mismos campos y limites que el registro."""


class EstadoEmpresaUpdate(BaseModel):
    # 'Inactiva' no se asigna aquí: tiene sus rutas propias (inactivar/reactivar).
    estado: Literal["Activa", "Suspendida"]


class SedeCreate(BaseModel):
    nombre_sede: str
    direccion: str
    ciudad: str
    departamento: Optional[str] = None
    pais: Optional[str] = None
    es_principal: bool = False
    estado: str = "Activa"

    @field_validator("ciudad", "departamento")
    @classmethod
    def validar_ubicacion_sede(cls, valor: Optional[str]) -> Optional[str]:
        if valor is None:
            return None
        valor = valor.strip()
        if not valor:
            return None
        return _validar_solo_letras_espacios(valor, "La ubicación")


class SedeUpdate(BaseModel):
    nombre_sede: Optional[str] = None
    direccion: Optional[str] = None
    ciudad: Optional[str] = None
    departamento: Optional[str] = None
    pais: Optional[str] = None
    es_principal: Optional[bool] = None
    estado: Optional[str] = None


class ContactoCreate(BaseModel):
    nombre: str = Field(..., min_length=3, max_length=150)
    cargo: Optional[str] = Field(default=None, max_length=100)
    telefono: Optional[str] = Field(default=None, max_length=30)
    correo: Optional[EmailStr] = None

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, valor: str) -> str:
        return _validar_solo_letras_espacios(valor, "El nombre")

    @field_validator("cargo")
    @classmethod
    def validar_cargo(cls, valor: Optional[str]) -> Optional[str]:
        if valor is None or not valor:
            return valor
        return _validar_solo_letras_espacios(valor, "El cargo")

    @field_validator("telefono")
    @classmethod
    def validar_telefono(cls, valor: Optional[str]) -> Optional[str]:
        if valor is None or not valor:
            return valor
        return _validar_solo_digitos(valor, "El teléfono")


class ContactoUpdate(BaseModel):
    nombre: Optional[str] = Field(default=None, min_length=3, max_length=150)
    cargo: Optional[str] = Field(default=None, max_length=100)
    telefono: Optional[str] = Field(default=None, max_length=30)
    correo: Optional[EmailStr] = None

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, valor: Optional[str]) -> Optional[str]:
        if valor is None:
            return None
        return _validar_solo_letras_espacios(valor, "El nombre")

    @field_validator("cargo")
    @classmethod
    def validar_cargo(cls, valor: Optional[str]) -> Optional[str]:
        if valor is None or not valor:
            return valor
        return _validar_solo_letras_espacios(valor, "El cargo")

    @field_validator("telefono")
    @classmethod
    def validar_telefono(cls, valor: Optional[str]) -> Optional[str]:
        if valor is None or not valor:
            return valor
        return _validar_solo_digitos(valor, "El teléfono")


class RevisionDocumento(BaseModel):
    """Cuerpo de EMP-017 (rechazar) y EMP-019 (solicitar corrección)."""

    observaciones: str = Field(
        ...,
        min_length=5,
        max_length=1000,
        description="Motivo del rechazo o corrección pedida. Lo ve la empresa.",
    )


class AprobacionDocumento(BaseModel):
    """Cuerpo de EMP-018 (aprobar). Las observaciones son opcionales."""

    observaciones: Optional[str] = Field(default=None, max_length=1000)


class DireccionSede(BaseModel):
    """Cuerpo de EMP-025 (agregar dirección) y EMP-026 (editarla)."""

    direccion: str = Field(..., min_length=5, max_length=255)


@router.get("/")
async def get_empresas(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_BUSQUEDA, auxiliar=delegable("EMP-003", "EMP-004", "EMP-005")))
):
    if _normalize_role_name(current_user.get("role_name")) == "auditor":
        return await EmpresasService(db).get_empresas_de_auditor(str(current_user.get("id_usuario")))
    return await EmpresasService(db).get_all_empresas()


@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_empresa(
    data: EmpresaCreate,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-001")))
):
    # Si la registra una cuenta de empresa, queda vinculada a ella (user_empresa).
    es_empresa = _normalize_role_name(current_user.get("role_name")) == "empresa"
    id_usuario = str(current_user.get("id_usuario")) if es_empresa else None
    return await EmpresasService(db).create_empresa(data.model_dump(), id_usuario)


# Debe declararse antes de "/{id_empresa}": si no, "mias" se tomaría como id.
@router.get("/mias")
async def get_mis_empresas(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Empresas a las que está vinculado el usuario autenticado."""
    return await EmpresasService(db).get_empresas_de_usuario(str(current_user.get("id_usuario")))


# La consulta pública (M11) se movió a `modules/consultas_p/`, donde responde
# bajo `/api/consultas-publicas/...` en vez de colgar del prefijo de empresas.


@router.get("/{id_empresa}")
async def get_empresa(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-003")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    empresa = await servicio.get_empresa_by_id(id_empresa)
    if not empresa:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")
    if _normalize_role_name(current_user.get("role_name")) == "auditor":
        return servicio.datos_para_auditor(dict(empresa))
    return empresa


@router.put("/{id_empresa}")
async def update_empresa(
    id_empresa: IdUUID,
    data: EmpresaUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-002")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    updated = await servicio.update_empresa(id_empresa, data.model_dump())
    if not updated:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")
    return updated


# ============================================================
# ESTADO DE LA EMPRESA (EMP-006 / EMP-007 / EMP-008)
# ============================================================

@router.patch("/{id_empresa}/estado", summary="EMP-006 · Cambiar estado de la empresa")
async def cambiar_estado_empresa(
    id_empresa: IdUUID,
    data: EstadoEmpresaUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_ESTADO + ROLES_CON_APROBACION, auxiliar=con_aprobacion("EMP-006")))
):
    """Pasa la empresa entre 'Activa' y 'Suspendida'. El Auxiliar solo lo solicita."""
    if _requiere_aprobacion(current_user):
        return await _solicitar_aprobacion(db, current_user, "EMP-006", id_empresa, {"estado": data.estado})
    return await EmpresasService(db).cambiar_estado(id_empresa, data.estado)


@router.post("/{id_empresa}/inactivar", summary="EMP-007 · Inactivar empresa")
async def inactivar_empresa(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_ESTADO + ROLES_CON_APROBACION, auxiliar=con_aprobacion("EMP-007")))
):
    if _requiere_aprobacion(current_user):
        return await _solicitar_aprobacion(db, current_user, "EMP-007", id_empresa, {})
    return await EmpresasService(db).inactivar(id_empresa)


@router.post("/{id_empresa}/reactivar", summary="EMP-008 · Reactivar empresa")
async def reactivar_empresa(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_REACTIVACION + ROLES_CON_APROBACION, auxiliar=con_aprobacion("EMP-008")))
):
    if _requiere_aprobacion(current_user):
        return await _solicitar_aprobacion(db, current_user, "EMP-008", id_empresa, {})
    return await EmpresasService(db).reactivar(id_empresa)


@router.get("/{id_empresa}/solicitudes")
async def get_historial_empresa(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-009")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    return await servicio.get_historial_solicitudes_by_empresa(id_empresa)


@router.get("/{id_empresa}/sedes")
async def get_sedes_empresa(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-030", "EMP-024")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    return await servicio.get_sedes_by_empresa(id_empresa)


@router.post("/{id_empresa}/sedes", status_code=status.HTTP_201_CREATED)
async def create_sede_empresa(
    id_empresa: IdUUID,
    data: SedeCreate,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-021")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    sede = await servicio.create_sede(id_empresa, data.model_dump())
    if not sede:
        raise HTTPException(status_code=404, detail="No se pudo crear la sede")
    return sede


@router.get("/{id_empresa}/sedes/{id_sede}")
async def get_sede_empresa(
    id_empresa: IdUUID,
    id_sede: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-024")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    sede = await servicio.get_sede_by_id(id_empresa, id_sede)
    if not sede:
        raise HTTPException(status_code=404, detail="Sede no encontrada")
    return sede


@router.put("/{id_empresa}/sedes/{id_sede}", summary="EMP-022 · Editar sede")
async def update_sede_empresa(
    id_empresa: IdUUID,
    id_sede: IdUUID,
    data: SedeUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-022")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    updated = await servicio.update_sede(id_empresa, id_sede, data.model_dump(exclude_unset=True))
    if not updated:
        raise HTTPException(status_code=404, detail="Sede no encontrada")
    return updated


@router.patch(
    "/{id_empresa}/sedes/{id_sede}/direccion",
    summary="EMP-025 · Agregar dirección de sede (EMP-026 si ya tenía)",
)
async def set_direccion_sede(
    id_empresa: IdUUID,
    id_sede: IdUUID,
    data: DireccionSede,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-025", "EMP-026")))
):
    """
    Deja la dirección de la sede. La hoja separa registrarla (EMP-025) de
    editarla (EMP-026); aquí es la misma ruta y la respuesta dice cuál de las
    dos ocurrió, para que la pantalla no tenga que adivinarlo.
    """
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)

    sede = await servicio.get_sede_by_id(id_empresa, id_sede)
    if not sede:
        raise HTTPException(status_code=404, detail="Sede no encontrada")

    tenia_direccion = bool((sede.get("direccion") or "").strip())
    actualizada = await servicio.update_sede(id_empresa, id_sede, {"direccion": data.direccion})
    return {
        "permiso": "EMP-026" if tenia_direccion else "EMP-025",
        "accion": "Dirección actualizada" if tenia_direccion else "Dirección registrada",
        "sede": actualizada,
    }


@router.delete("/{id_empresa}/sedes/{id_sede}")
async def delete_sede_empresa(
    id_empresa: IdUUID,
    id_sede: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_ELIMINACION + ROLES_CON_APROBACION, auxiliar=con_aprobacion("EMP-023")))
):
    if _requiere_aprobacion(current_user):
        return await _solicitar_aprobacion(db, current_user, "EMP-023", id_empresa, {"id_sede": id_sede})

    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    deleted = await servicio.delete_sede(id_empresa, id_sede)
    if not deleted:
        raise HTTPException(status_code=404, detail="Sede no encontrada")
    return {"message": "Sede eliminada correctamente", "sede": deleted}


# ============================================================
# CONTACTOS DE SEDE (EMP-027 / EMP-028 / EMP-029)
# ============================================================

@router.get("/{id_empresa}/sedes/{id_sede}/contactos", summary="EMP-024 · Consultar contactos de la sede")
async def get_contactos_sede(
    id_empresa: IdUUID,
    id_sede: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-024")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    return await servicio.get_contactos(id_empresa, id_sede)


@router.post(
    "/{id_empresa}/sedes/{id_sede}/contactos",
    status_code=status.HTTP_201_CREATED,
    summary="EMP-027 · Registrar contacto de sede",
)
async def create_contacto_sede(
    id_empresa: IdUUID,
    id_sede: IdUUID,
    data: ContactoCreate,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-027")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    return await servicio.create_contacto(id_empresa, id_sede, data.model_dump())


@router.put("/{id_empresa}/sedes/{id_sede}/contactos/{id_contacto}", summary="EMP-028 · Editar contacto")
async def update_contacto_sede(
    id_empresa: IdUUID,
    id_sede: IdUUID,
    id_contacto: IdUUID,
    data: ContactoUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-028")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    return await servicio.update_contacto(
        id_empresa, id_sede, id_contacto, data.model_dump(exclude_unset=True)
    )


@router.delete("/{id_empresa}/sedes/{id_sede}/contactos/{id_contacto}", summary="EMP-029 · Eliminar contacto")
async def delete_contacto_sede(
    id_empresa: IdUUID,
    id_sede: IdUUID,
    id_contacto: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_ELIMINACION + ROLES_CON_APROBACION, auxiliar=con_aprobacion("EMP-029")))
):
    if _requiere_aprobacion(current_user):
        return await _solicitar_aprobacion(
            db, current_user, "EMP-029", id_empresa, {"id_sede": id_sede, "id_contacto": id_contacto}
        )

    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    contacto = await servicio.delete_contacto(id_empresa, id_sede, id_contacto)
    return {"message": "Contacto eliminado correctamente", "contacto": contacto}


# ============================================================
# DOCUMENTOS DE SOPORTE (EMP-011 a EMP-020)
# ============================================================


@router.get("/{id_empresa}/documentos", summary="EMP-015 · Consultar documentos de la empresa")
async def get_documentos_empresa(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-015")))
):
    servicio = EmpresasService(db)
    await servicio.exigir_acceso(current_user, id_empresa)
    return await servicio.get_documentos_by_empresa(id_empresa)


@router.get("/{id_empresa}/documentos/tipos", summary="EMP-011 · Tipos de documento admitidos")
async def get_tipos_documento(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-011", "EMP-012", "EMP-015")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return {"tipos": list(TIPOS_DOCUMENTO), "obligatorios": list(DOCUMENTOS_LEGALES_OBLIGATORIOS)}


@router.get(
    "/{id_empresa}/requisitos",
    summary="Lista de verificación: documentos legales obligatorios y sedes",
)
async def get_requisitos_empresa(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-015")))
):
    """
    Lo que la empresa necesita antes de radicar una solicitud (y lo que el
    Coordinador revisa antes de aprobarla). Ver modules/empresas/requisitos_empresa.py.
    """
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    try:
        UUID(str(id_empresa))
    except ValueError:
        raise HTTPException(status_code=404, detail="Empresa no encontrada")
    return await requisitos_empresa(db, id_empresa)


@router.get("/{id_empresa}/documentos/historial", summary="EMP-020 · Historial documental")
async def get_historial_documental(
    id_empresa: IdUUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-020")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return await DocumentoEmpresaService(db).historial(UUID(id_empresa))


@router.post(
    "/{id_empresa}/documentos",
    status_code=status.HTTP_201_CREATED,
    summary="EMP-011 · Subir documento de soporte",
)
async def subir_documento_empresa(
    id_empresa: IdUUID,
    archivo: UploadFile = File(...),
    tipo_documento: str = Form(...),
    numero_documento: Optional[str] = Form(default=None),
    fecha_expedicion: Optional[date] = Form(default=None),
    fecha_vencimiento: Optional[date] = Form(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-011")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return await DocumentoEmpresaService(db).subir(
        UUID(id_empresa),
        archivo,
        tipo_documento,
        current_user,
        numero_documento=numero_documento,
        fecha_expedicion=fecha_expedicion,
        fecha_vencimiento=fecha_vencimiento,
    )


@router.put("/{id_empresa}/documentos/{id_documento}", summary="EMP-012 · Reemplazar documento")
async def reemplazar_documento_empresa(
    id_empresa: IdUUID,
    id_documento: UUID,
    archivo: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-012")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return await DocumentoEmpresaService(db).reemplazar(
        UUID(id_empresa), id_documento, archivo, current_user
    )


@router.get(
    "/{id_empresa}/documentos/{id_documento}/archivo",
    response_class=FileResponse,
    summary="EMP-014 · Descargar documento",
)
async def descargar_documento_empresa(
    id_empresa: IdUUID,
    id_documento: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_CONSULTA, auxiliar=delegable("EMP-014")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    servicio = DocumentoEmpresaService(db)
    documento = await servicio._obtener(UUID(id_empresa), id_documento)
    ruta = await servicio.ruta_disponible(documento["url_archivo"] or "")
    if not documento["url_archivo"] or not ruta.is_file():
        raise HTTPException(status_code=404, detail="El archivo ya no está disponible.")
    return FileResponse(path=ruta, filename=documento["nombre_archivo"] or ruta.name)


@router.get(
    "/{id_empresa}/documentos/{id_documento}/validar",
    summary="EMP-016 · Validar documento (automático/manual)",
)
async def validar_documento_empresa(
    id_empresa: IdUUID,
    id_documento: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_REVISION_DOC, auxiliar=delegable("EMP-016")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return await DocumentoEmpresaService(db).validar(UUID(id_empresa), id_documento)


@router.post("/{id_empresa}/documentos/{id_documento}/aprobar", summary="EMP-018 · Aprobar documento")
async def aprobar_documento_empresa(
    id_empresa: IdUUID,
    id_documento: UUID,
    data: AprobacionDocumento,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_REVISION_DOC, auxiliar=delegable("EMP-018")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return await DocumentoEmpresaService(db).revisar(
        UUID(id_empresa), id_documento, ESTADO_APROBADO, data.observaciones, current_user
    )


@router.post(
    "/{id_empresa}/documentos/{id_documento}/rechazar",
    summary="EMP-017 · Rechazar documento con motivo",
)
async def rechazar_documento_empresa(
    id_empresa: IdUUID,
    id_documento: UUID,
    data: RevisionDocumento,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_REVISION_DOC, auxiliar=delegable("EMP-017")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return await DocumentoEmpresaService(db).revisar(
        UUID(id_empresa), id_documento, ESTADO_RECHAZADO, data.observaciones, current_user
    )


@router.post(
    "/{id_empresa}/documentos/{id_documento}/correccion",
    summary="EMP-019 · Solicitar corrección del documento",
)
async def solicitar_correccion_documento(
    id_empresa: IdUUID,
    id_documento: UUID,
    data: RevisionDocumento,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_REVISION_DOC, auxiliar=delegable("EMP-019")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return await DocumentoEmpresaService(db).revisar(
        UUID(id_empresa), id_documento, ESTADO_CORRECCION, data.observaciones, current_user
    )


@router.get(
    "/{id_empresa}/documentos/{id_documento}/historial",
    summary="EMP-020 · Historial de un documento",
)
async def get_historial_de_documento(
    id_empresa: IdUUID,
    id_documento: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_role(ROLES_GESTION, auxiliar=delegable("EMP-020")))
):
    await EmpresasService(db).exigir_acceso(current_user, id_empresa)
    return await DocumentoEmpresaService(db).historial(UUID(id_empresa), id_documento)
