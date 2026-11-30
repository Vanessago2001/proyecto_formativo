import asyncio
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

import pytest
from fastapi import HTTPException
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, Encoding, pkcs12
from cryptography.x509.oid import NameOID

from modules.certificados.certificados_permissions import (
    PERMISOS_M9,
    NivelPermiso,
    marcar_aprobacion,
    nivel_permiso,
    tiene_permiso,
)
from modules.certificados.certificados_service import (
    certificado_esta_vigente,
    es_usuario_comite,
    es_usuario_empresa,
    validar_transicion,
)
from modules.certificados.certificados_pdf import generar_pdf_certificado


class FakeResult:
    def __init__(self, rows):
        self.rows = rows if isinstance(rows, list) else [rows]

    def mappings(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows

    def one(self):
        return self.rows[0]


class FakeDatabase:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.commits = 0
        self.executions = []

    async def execute(self, *args, **kwargs):
        self.executions.append((args, kwargs))
        return FakeResult(self.responses.pop(0))

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None


def _public_certificate_row(**overrides):
    return {
        "id_certificado": "11111111-1111-4111-8111-111111111111",
        "codigo_verificacion": "CS-2026-000001",
        "id_comite": "22222222-2222-4222-8222-222222222222",
        "url_certificado": None,
        "fecha_vencimiento": date.today() + timedelta(days=30),
        "estado_certificado": "VIGENTE",
        "fecha_emision": date.today(),
        "publico_certificado": True,
        "id_solicitud": "33333333-3333-4333-8333-333333333333",
        "id_alcance": "44444444-4444-4444-8444-444444444444",
        "fecha_registro": date.today(),
        "fecha_revocacion": None,
        "id_firmante": "66666666-6666-4666-8666-666666666666",
        "codigo_hash": "a" * 64,
        "huella_pdf": "c" * 64,
        "huella_firmante": "b" * 64,
        "nombre_firmante": "Líder de prueba",
        "numero_radicado": "RAD-2026-000001",
        "id_empresa": "55555555-5555-4555-8555-555555555555",
        "empresa": "Empresa pública",
        "nit": "900123456",
        "correo": "privado@example.com",
        "norma_codigo": "ISO 9001",
        "norma": "Sistemas de gestión de calidad",
        "norma_version": "2015",
        "alcance": "Fabricación",
        **overrides,
    }


@pytest.mark.parametrize(
    ("codigo", "expected"),
    [
        ("CER-001", ("V", "V", "V", "F", "F", "F", "F", "F")),
        ("CER-010", ("V", "V", "REQ", "F", "F", "F", "F", "F")),
        ("CER-016", ("SA", "V", "F", "F", "F", "F", "F", "F")),
        ("CER-022", ("SA", "F", "F", "F", "F", "F", "F", "F")),
    ],
)
def test_matriz_m9_transcribe_celdas(codigo, expected):
    assert tuple(value.value for value in PERMISOS_M9[codigo][1]) == expected


def test_req_concede_permiso_y_sa_lo_ejerce_el_coordinador():
    assert nivel_permiso("CER-010", "Auxiliar") is NivelPermiso.REQUIERE_APROBACION
    assert tiene_permiso("CER-010", "Auxiliar")
    # CER-022 era exclusivo del Super Administrador (retirado): ahora es del Coordinador.
    assert tiene_permiso("CER-022", "Coordinador")
    assert not tiene_permiso("CER-022", "Super Administrador")
    assert not tiene_permiso("CER-022", "Auxiliar")


def test_cer010_no_concede_firma_al_rol_comite_en_general():
    assert nivel_permiso("CER-010", "Comité") is NivelPermiso.DENEGADO
    assert not tiene_permiso("CER-010", "Comité")


def test_excepcion_de_firma_solo_entrega_contexto_comite_al_servicio_asignado():
    from modules.certificados.certificados_router import (
        requiere_firma_lider_o_permiso,
        requiere_permiso_o_lider,
    )

    dependencia = requiere_firma_lider_o_permiso()
    usuario_comite = asyncio.run(dependencia({
        "id_usuario": "11111111-1111-4111-8111-111111111111",
        "role_name": "Comité",
    }))
    usuario_auxiliar = asyncio.run(dependencia({
        "id_usuario": "22222222-2222-4222-8222-222222222222",
        "role_name": "Auxiliar",
    }))

    assert usuario_comite["id_usuario"] == "11111111-1111-4111-8111-111111111111"
    assert usuario_auxiliar["requiere_aprobacion"] is True
    assert asyncio.run(requiere_permiso_o_lider("CER-011")({
        "id_usuario": "11111111-1111-4111-8111-111111111111",
        "role_name": "Comité",
    }))["role_name"] == "Comité"
    assert es_usuario_comite({"role_name": "Comité de Certificación"})


def test_lider_del_comite_solo_lista_sus_certificados_pendientes():
    from modules.certificados.certificados_service import CertificadosService

    id_lider = "11111111-1111-4111-8111-111111111111"
    id_asignacion = "33333333-3333-4333-8333-333333333333"
    certificados = [{
        "id_certificado": "44444444-4444-4444-8444-444444444444",
        "codigo_verificacion": "CS-2026-000001",
        "estado_certificado": "PENDIENTE_FIRMA",
    }]
    db = FakeDatabase(certificados)

    resultado = asyncio.run(CertificadosService(db).listar(
        {"id_usuario": id_lider, "role_name": "Comité"}
    ))

    assert resultado == certificados
    # 17/11/2026: líder por expediente. Los pendientes de firma son los cuya
    # asignación de líder vigente (la de su expediente) es de este usuario.
    sql = str(db.executions[0][0][0])
    assert "TRIM(UPPER(c.estado_certificado)) = :estado_pendiente" in sql
    assert "al.id_asignacion = c.id_asignacion_lider" in sql and "al.fecha_fin IS NULL" in sql
    assert db.executions[0][0][1]["id_usuario_lider"] == id_lider
    assert id_asignacion  # la asignación concreta la da el certificado


def test_usuario_comite_no_lider_ve_expedidos_pero_no_pendientes_de_firma():
    """
    17/11/2026: el Comité consulta los certificados vigentes, suspendidos y
    cancelados (CER-011); solo el líder vigente ve además los pendientes de
    firma que tiene asignados. Un miembro que no es líder ya no recibe 403.
    """
    from modules.certificados.certificados_service import CertificadosService

    db = FakeDatabase([])
    asyncio.run(CertificadosService(db).listar({
        "id_usuario": "99999999-9999-4999-8999-999999999999",
        "role_name": "Comité",
    }))

    sql, parametros = db.executions[-1][0][0], db.executions[-1][0][1]
    assert "IN (:estado_vigente, :estado_suspendido, 'CANCELADO')" in str(sql)
    # Los pendientes solo si la asignación del certificado es de quien consulta.
    assert parametros["id_usuario_lider"] == "99999999-9999-4999-8999-999999999999"
    # Imparcialidad: los de expedientes en los que está impedido no aparecen.
    assert parametros["imp_usuario"] == "99999999-9999-4999-8999-999999999999"
    assert "IS NULL" in str(sql) and "apelacion ap" in str(sql)


def test_lider_asignado_puede_listar_abrir_y_previsualizar_certificado():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from core.database import get_db
    from core.security import get_current_user
    from modules.certificados.certificados_router import router

    certificado = _public_certificate_row(
        estado_certificado="PENDIENTE_FIRMA",
        fecha_emision=None,
        publico_certificado=False,
        id_asignacion_lider="33333333-3333-4333-8333-333333333333",
        id_firmante=None,
        huella_firmante=None,
        huella_pdf=None,
    )
    db = FakeDatabase()
    usuario = {
        "id_usuario": "11111111-1111-4111-8111-111111111111",
        "role_name": "Comité",
    }
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: usuario

    async def override_db():
        yield db

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    db.responses = [[certificado]]
    listado = client.get("/certificados/")
    assert listado.status_code == 200
    assert listado.json()[0]["estado_certificado"] == "PENDIENTE_FIRMA"

    fila_asignada = {
        "estado_certificado": "PENDIENTE_FIRMA",
        "id_usuario": usuario["id_usuario"],
        "id_rol_comite": 7,
    }
    # Tras leer el certificado se verifica la imparcialidad (no impedido).
    db.responses = [fila_asignada, certificado, {"impedimento": None}]
    detalle = client.get(f"/certificados/{certificado['id_certificado']}")
    assert detalle.status_code == 200
    assert detalle.json()["estado_certificado"] == "PENDIENTE_FIRMA"

    db.responses = [fila_asignada, certificado, {"impedimento": None}]
    vista_previa = client.get(f"/certificados/{certificado['id_certificado']}/pdf/preview")
    assert vista_previa.status_code == 200
    assert vista_previa.headers["content-type"] == "application/pdf"
    assert vista_previa.content.startswith(b"%PDF-")


def test_empresa_titular_lista_certificado_firmado_aunque_no_sea_publico():
    from modules.certificados.certificados_service import CertificadosService

    id_empresa = "55555555-5555-4555-8555-555555555555"
    certificado = _public_certificate_row(publico_certificado=False)
    db = FakeDatabase([{"id_empresa": id_empresa}], [certificado])

    resultado = asyncio.run(CertificadosService(db).listar({
        "id_usuario": "77777777-7777-4777-8777-777777777777",
        "role_name": "Empresa",
    }))

    assert resultado == [certificado]
    consulta = str(db.executions[1][0][0])
    assert "s.id_empresa IN (:empresa_0)" in consulta
    assert "WHERE c.publico_certificado" not in consulta


def test_empresa_titular_puede_descargar_pdf_firmado_no_publicado(tmp_path, monkeypatch):
    from core.config import settings
    from modules.certificados.certificados_router import descargar_certificado

    assert nivel_permiso("CER-012", "Empresa") is NivelPermiso.CONCEDIDO
    certificado = _public_certificate_row(
        publico_certificado=False,
        huella_pdf=hashlib.sha256(b"%PDF-1.4 firmado").hexdigest(),
    )
    id_certificado = UUID(certificado["id_certificado"])
    monkeypatch.setattr(settings, "CERTIFICADOS_STORAGE_DIR", str(tmp_path))
    (tmp_path / f"{id_certificado}.pdf").write_bytes(b"%PDF-1.4 firmado")
    db = FakeDatabase(
        certificado,
        [{"id_empresa": certificado["id_empresa"]}],
        certificado,
        [{"id_empresa": certificado["id_empresa"]}],
    )

    respuesta = asyncio.run(descargar_certificado(
        id_certificado,
        {"id_usuario": "77777777-7777-4777-8777-777777777777", "role_name": "Empresa"},
        db,
    ))

    assert respuesta.status_code == 200
    assert respuesta.media_type == "application/pdf"
    assert respuesta.body == b"%PDF-1.4 firmado"


def test_comite_ya_no_gestiona_certificados():
    # 20/11/2026: el Comité solo firma (líder del expediente).
    for codigo in ("CER-011", "CER-012", "CER-015", "CER-016", "CER-017", "CER-018", "CER-019"):
        assert not tiene_permiso(codigo, "Comité"), codigo


def test_marcar_aprobacion_identifica_acciones_req():
    respuesta = marcar_aprobacion({"id": "cert-1"}, {"requiere_aprobacion": True})

    assert respuesta == {"id": "cert-1", "requiere_aprobacion": True}


def test_alias_de_empresa_se_reconoce_para_restringir_titularidad():
    assert es_usuario_empresa({"role_name": "Empresario"})
    assert not es_usuario_empresa({"role_name": "Administrador"})


def test_vigencia_requiere_estado_y_fecha_no_vencidos():
    assert certificado_esta_vigente({"estado_certificado": "VIGENTE", "fecha_vencimiento": date.today()})
    assert not certificado_esta_vigente({"estado_certificado": "VIGENTE", "fecha_vencimiento": date.today() - timedelta(days=1)})
    assert not certificado_esta_vigente({"estado_certificado": "SUSPENDIDO", "fecha_vencimiento": date.today() + timedelta(days=1)})
    assert not certificado_esta_vigente({"estado_certificado": "VIGENTE", "fecha_vencimiento": None})


def test_detalle_para_rol_publico_no_expone_identificadores_ni_correo():
    from modules.certificados.certificados_service import CertificadosService

    servicio = CertificadosService(FakeDatabase(_public_certificate_row()))
    detalle = asyncio.run(servicio._obtener("11111111-1111-4111-8111-111111111111", {"role_name": "Publico"}))

    assert detalle["codigo_verificacion"] == "CS-2026-000001"
    assert "correo" not in detalle
    assert "id_certificado" not in detalle
    assert "id_empresa" not in detalle
    assert "id_solicitud" not in detalle


def test_rol_publico_no_puede_consultar_certificado_no_publicado():
    from modules.certificados.certificados_service import CertificadosService

    servicio = CertificadosService(FakeDatabase(_public_certificate_row(publico_certificado=False)))
    with pytest.raises(HTTPException) as error:
        asyncio.run(servicio._obtener("11111111-1111-4111-8111-111111111111", {"role_name": "Publico"}))

    assert error.value.status_code == 404


def test_historial_publico_no_incluye_motivo_ni_nombre_interno():
    from modules.certificados.certificados_service import CertificadosService

    rows = _public_certificate_row()
    historial = [{
        "estado_nuevo": "VIGENTE",
        "fecha": date.today(),
    }]
    servicio = CertificadosService(FakeDatabase(rows, historial))
    resultado = asyncio.run(servicio.historial("11111111-1111-4111-8111-111111111111", {"role_name": "Publico"}))

    assert resultado == historial


def test_metricas_publicas_solo_contabilizan_resultado_publico():
    from modules.certificados.certificados_service import CertificadosService

    resultado = asyncio.run(
        CertificadosService(FakeDatabase({"total": 4, "proximos_a_vencer": 1})).metricas_publicas()
    )

    assert resultado == {
        "total": 4,
        "vigentes": 4,
        "publicados": 4,
        "proximos_a_vencer": 1,
    }


def test_no_se_publica_sin_archivo_oficial_registrado():
    from uuid import UUID

    from modules.certificados.certificados_service import CertificadosService

    servicio = CertificadosService(FakeDatabase({
        "estado_certificado": "VIGENTE",
        "fecha_vencimiento": date.today() + timedelta(days=10),
        "url_certificado": None,
    }))

    with pytest.raises(HTTPException) as error:
        asyncio.run(servicio.cambiar_publicacion(
            UUID("11111111-1111-4111-8111-111111111111"), True, {"id_usuario": "admin"}
        ))

    assert error.value.status_code == 409


def test_no_se_publica_si_falta_la_firma_o_una_de_sus_huellas():
    from uuid import UUID

    from modules.certificados.certificados_service import CertificadosService

    servicio = CertificadosService(FakeDatabase({
        "estado_certificado": "VIGENTE",
        "fecha_vencimiento": date.today() + timedelta(days=10),
        "url_certificado": "/certificados/test/pdf",
        "id_firmante": "66666666-6666-4666-8666-666666666666",
        "huella_firmante": "b" * 64,
        "codigo_hash": "a" * 64,
        "huella_pdf": None,
    }))

    with pytest.raises(HTTPException) as error:
        asyncio.run(servicio.cambiar_publicacion(
            UUID("11111111-1111-4111-8111-111111111111"), True, {"id_usuario": "admin"}
        ))

    assert error.value.status_code == 409


def test_solo_la_cuenta_del_lider_asignado_puede_firmar():
    from uuid import UUID

    from modules.certificados.certificados_service import CertificadosService

    servicio = CertificadosService(FakeDatabase(
        [],
        {
            "estado_certificado": "PENDIENTE_FIRMA",
            "id_asignacion_lider": "33333333-3333-4333-8333-333333333333",
            "id_lider": "11111111-1111-4111-8111-111111111111",
            "nombre_lider": "Líder asignado",
            "correo_lider": "lider@example.test",
        },
    ))

    with pytest.raises(HTTPException) as error:
        asyncio.run(servicio.firmar_con_lider_asignado(
            UUID("22222222-2222-4222-8222-222222222222"),
            {"id_usuario": "99999999-9999-4999-8999-999999999999", "role_name": "Comité"},
        ))

    assert error.value.status_code == 403


def test_reasignacion_actualiza_snapshot_de_certificados_pendientes():
    from modules.certificados.certificados_service import CertificadosService

    id_nuevo_lider = "11111111-1111-4111-8111-111111111111"
    db = FakeDatabase(
        [],
        {"id_usuario": id_nuevo_lider, "nombre": "Nuevo líder", "correo": "nuevo@example.test"},
        {"id_asignacion": "22222222-2222-4222-8222-222222222222", "id_usuario": "33333333-3333-4333-8333-333333333333"},
        {},
        {},
        [{"id_certificado": "44444444-4444-4444-8444-444444444444", "codigo_verificacion": "CS-2026-000001"}],
        {},
        {"id_asignacion": "55555555-5555-4555-8555-555555555555", "id_usuario": id_nuevo_lider, "nombre": "Nuevo líder", "correo": "nuevo@example.test"},
    )

    lider = asyncio.run(CertificadosService(db).asignar_lider_comite(
        UUID(id_nuevo_lider), {"id_usuario": "66666666-6666-4666-8666-666666666666"}
    ))

    assert str(lider["id_usuario"]) == id_nuevo_lider
    query_update, parametros_update = db.executions[5][0]
    assert "UPDATE certificado" in str(query_update)
    assert parametros_update["estado"] == "PENDIENTE_FIRMA"
    assert parametros_update["id_asignacion"]


def test_el_alcance_ya_no_es_un_permiso_ni_una_ruta_de_certificados():
    from modules.certificados.certificados_router import router
    from modules.certificados.certificados_service import CertificadosService

    assert "CER-008" not in PERMISOS_M9 and "CER-030" not in PERMISOS_M9
    assert not any("alcance" in getattr(ruta, "path", "") for ruta in router.routes)
    assert not hasattr(CertificadosService, "actualizar_alcance")


def test_pdf_del_certificado_no_muestra_alcance():
    import modules.certificados.certificados_pdf as cert_pdf

    capturado = {}
    original = cert_pdf.construir_pdf_institucional
    try:
        cert_pdf.construir_pdf_institucional = lambda **kw: capturado.update(kw) or b"%PDF"
        generar_pdf_certificado(_public_certificate_row())
    finally:
        cert_pdf.construir_pdf_institucional = original
    etiquetas = [etiqueta for _, campos in capturado["secciones"] for etiqueta, _ in campos]
    assert not any("alcance" in etiqueta.lower() for etiqueta in etiquetas)


def test_firma_pades_usa_el_p12_del_lider_y_devuelve_huellas(tmp_path, monkeypatch):
    from core.config import settings
    from core.pdf import construir_pdf
    from modules.certificados.firma_pades import firmar_pdf_pades

    id_lider = UUID("11111111-1111-4111-8111-111111111111")
    correo = "lider.comite@example.test"
    password = b"solo-para-prueba"
    clave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sujeto = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "Lider de prueba"),
        x509.NameAttribute(NameOID.EMAIL_ADDRESS, correo),
    ])
    ahora = datetime.now(timezone.utc).replace(tzinfo=None)
    certificado = (
        x509.CertificateBuilder()
        .subject_name(sujeto)
        .issuer_name(sujeto)
        .public_key(clave.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(ahora - timedelta(minutes=1))
        .not_valid_after(ahora + timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.RFC822Name(correo)]), critical=False)
        .sign(clave, hashes.SHA256())
    )
    p12 = pkcs12.serialize_key_and_certificates(
        b"lider-prueba",
        clave,
        certificado,
        None,
        BestAvailableEncryption(password),
    )
    (tmp_path / f"{id_lider}.p12").write_bytes(p12)
    raiz_ca = tmp_path / "raiz-prueba.pem"
    raiz_ca.write_bytes(certificado.public_bytes(Encoding.PEM))
    monkeypatch.setattr(settings, "CERTIFICADOS_FIRMA_DIR", str(tmp_path))
    monkeypatch.setattr(
        settings,
        "CERTIFICADOS_FIRMA_PASSWORDS_JSON",
        f'{{"{id_lider}": "{password.decode()}"}}',
    )
    monkeypatch.setattr(
        settings,
        "CERTIFICADOS_FIRMA_TRUST_ROOTS_JSON",
        json.dumps([str(raiz_ca)]),
    )

    pdf = construir_pdf("Certificado", "Empresa de prueba", [("Código", "CS-2026-000001")])
    firmado, huella_pdf, huella_certificado = firmar_pdf_pades(pdf, id_lider, correo)

    assert firmado.startswith(b"%PDF-")
    assert firmado != pdf
    assert len(huella_pdf) == 64
    assert huella_certificado == certificado.fingerprint(hashes.SHA256()).hex()

    from modules.certificados.certificados_service import CertificadosService

    id_asignacion = UUID("33333333-3333-4333-8333-333333333333")
    certificado_pendiente = _public_certificate_row(
        estado_certificado="PENDIENTE_FIRMA",
        fecha_emision=None,
        publico_certificado=False,
        id_asignacion_lider=str(id_asignacion),
        id_firmante=None,
        huella_firmante=None,
        huella_pdf=None,
    )
    certificado_firmado = {
        **certificado_pendiente,
        "estado_certificado": "VIGENTE",
        "id_firmante": str(id_lider),
        "huella_firmante": huella_certificado,
    }
    db = FakeDatabase(
        [],
        {
            "estado_certificado": "PENDIENTE_FIRMA",
            "id_asignacion_lider": str(id_asignacion),
            "id_lider": str(id_lider),
            "nombre_lider": "Lider de prueba",
            "correo_lider": correo,
        },
        certificado_pendiente,
        {},
        {},
        certificado_firmado,
    )
    carpeta_salida = tmp_path / "firmados"
    monkeypatch.setattr(settings, "CERTIFICADOS_STORAGE_DIR", str(carpeta_salida))
    resultado = asyncio.run(CertificadosService(db).firmar_con_lider_asignado(
        UUID(certificado_pendiente["id_certificado"]),
        {"id_usuario": str(id_lider), "role_name": "Comité"},
    ))
    archivo_final = carpeta_salida / f"{certificado_pendiente['id_certificado']}.pdf"

    assert resultado["estado_certificado"] == "VIGENTE"
    assert resultado["id_firmante"] == str(id_lider)
    assert resultado["huella_firmante"] == huella_certificado
    parametros_actualizacion = db.executions[3][0][1]
    assert parametros_actualizacion["huella_firmante"] == huella_certificado
    # 30/11/2026: al firmarse queda publicado en la consulta pública.
    assert "ELSE TRUE END" in str(db.executions[3][0][0])
    assert parametros_actualizacion["refirmar"] is False
    assert parametros_actualizacion["huella_pdf"] == hashlib.sha256(archivo_final.read_bytes()).hexdigest()
    assert db.commits == 1

    # Re-firma (30/11/2026): el certificado vigente vuelve a firmarse con el
    # diseño actual; conserva la fecha de emisión y su publicación.
    from datetime import date as _date
    pdf_anterior = archivo_final.read_bytes()
    vigente = {**certificado_firmado, "fecha_emision": _date(2026, 11, 17), "publico_certificado": True}
    db_refirma = FakeDatabase(
        [],
        {
            "estado_certificado": "VIGENTE",
            "id_asignacion_lider": str(id_asignacion),
            "id_lider": str(id_lider),
            "nombre_lider": "Lider de prueba",
            "correo_lider": correo,
        },
        vigente,
        {},
        {},
        vigente,
    )
    asyncio.run(CertificadosService(db_refirma).firmar_con_lider_asignado(
        UUID(certificado_pendiente["id_certificado"]),
        {"id_usuario": str(id_lider), "role_name": "Comité"},
        refirmar=True,
    ))
    actualizacion = db_refirma.executions[3][0][1]
    assert actualizacion["refirmar"] is True
    assert actualizacion["fecha_emision"] == _date(2026, 11, 17)
    assert archivo_final.read_bytes() != pdf_anterior
    assert actualizacion["huella_pdf"] == hashlib.sha256(archivo_final.read_bytes()).hexdigest()
    historial = [
        args[1] for args, _ in db_refirma.executions
        if len(args) > 1 and "historial_certificado" in str(args[0])
    ]
    assert historial and historial[0]["motivo"].startswith("PDF re-firmado con el diseño institucional")

    # Un pendiente de firma no se puede "re-firmar".
    db_pendiente = FakeDatabase([], {
        "estado_certificado": "PENDIENTE_FIRMA",
        "id_asignacion_lider": str(id_asignacion),
        "id_lider": str(id_lider),
        "nombre_lider": "Lider de prueba",
        "correo_lider": correo,
    })
    with pytest.raises(HTTPException) as error:
        asyncio.run(CertificadosService(db_pendiente).firmar_con_lider_asignado(
            UUID(certificado_pendiente["id_certificado"]),
            {"id_usuario": str(id_lider), "role_name": "Comité"},
            refirmar=True,
        ))
    assert error.value.status_code == 409


def test_firma_pades_rechaza_p12_de_otro_correo(tmp_path, monkeypatch):
    from core.config import settings
    from core.pdf import construir_pdf
    from modules.certificados.firma_pades import FirmaPadesError, firmar_pdf_pades

    id_lider = UUID("22222222-2222-4222-8222-222222222222")
    password = b"solo-para-prueba"
    clave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sujeto = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "Otra persona"),
        x509.NameAttribute(NameOID.EMAIL_ADDRESS, "otra.persona@example.test"),
    ])
    ahora = datetime.now(timezone.utc).replace(tzinfo=None)
    certificado = (
        x509.CertificateBuilder()
        .subject_name(sujeto)
        .issuer_name(sujeto)
        .public_key(clave.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(ahora - timedelta(minutes=1))
        .not_valid_after(ahora + timedelta(days=30))
        .add_extension(
            x509.SubjectAlternativeName([x509.RFC822Name("otra.persona@example.test")]),
            critical=False,
        )
        .sign(clave, hashes.SHA256())
    )
    p12 = pkcs12.serialize_key_and_certificates(
        b"otra-persona",
        clave,
        certificado,
        None,
        BestAvailableEncryption(password),
    )
    (tmp_path / f"{id_lider}.p12").write_bytes(p12)
    monkeypatch.setattr(settings, "CERTIFICADOS_FIRMA_DIR", str(tmp_path))
    monkeypatch.setattr(
        settings,
        "CERTIFICADOS_FIRMA_PASSWORDS_JSON",
        f'{{"{id_lider}": "{password.decode()}"}}',
    )

    with pytest.raises(FirmaPadesError, match="no coincide"):
        firmar_pdf_pades(
            construir_pdf("Certificado", "Empresa", []),
            id_lider,
            "lider.comite@example.test",
        )


def test_apr_usa_el_permiso_de_administrador():
    assert nivel_permiso("CER-011", "Administrador") is NivelPermiso.CONCEDIDO


def test_matriz_tiene_los_requisitos_sin_los_de_alcance():
    # CER-008 y CER-030 (alcance) se retiraron de la matriz.
    assert len(PERMISOS_M9) == 28
    assert set(PERMISOS_M9) == {f"CER-{number:03}" for number in range(1, 31)} - {"CER-008", "CER-030"}


@pytest.mark.parametrize(
    ("actual", "nuevo"),
    [("VIGENTE", "SUSPENDIDO"), ("VIGENTE", "CANCELADO"), ("SUSPENDIDO", "VIGENTE")],
)
def test_transiciones_de_estado_permitidas(actual, nuevo):
    validar_transicion(actual, nuevo)


@pytest.mark.parametrize(
    ("actual", "nuevo"),
    [("PENDIENTE_FIRMA", "VIGENTE"), ("CANCELADO", "VIGENTE"), ("VIGENTE", "VIGENTE")],
)
def test_transiciones_de_estado_invalidas(actual, nuevo):
    with pytest.raises(HTTPException) as error:
        validar_transicion(actual, nuevo)
    assert error.value.status_code == 409


def test_pdf_pendiente_de_firma_se_identifica_como_borrador():
    from tests.pdf_texto import texto_pdf

    pdf = generar_pdf_certificado({"estado_certificado": "PENDIENTE_FIRMA"})

    assert pdf.startswith(b"%PDF-1.4")
    texto = texto_pdf(pdf)
    assert "BORRADOR DE CERTIFICADO - PENDIENTE DE FIRMA" in texto
    assert "No constituye un certificado oficial" in texto
    assert "Pendiente de firma" in texto


def test_exportacion_de_certificados_ya_no_acepta_csv():
    # El CSV se quitó: solo Excel (xlsx) y PDF.
    from modules.reportes.exportacion_tabular import normalizar_formato

    with pytest.raises(HTTPException) as error:
        normalizar_formato("csv")
    assert error.value.status_code == 422
    assert normalizar_formato("excel") == "xlsx"
    assert normalizar_formato("pdf") == "pdf"

