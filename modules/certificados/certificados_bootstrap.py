"""Preparación idempotente de los objetos auxiliares de M9."""

from sqlalchemy import text

from core.database import AsyncSessionLocal
from core.logger import logger


async def preparar_modulo_certificados() -> None:
    async with AsyncSessionLocal() as session:
        try:
            await session.execute(text("""
                CREATE SEQUENCE IF NOT EXISTS certificado_codigo_seq
                    START WITH 1 INCREMENT BY 1;
            """))
            await session.execute(text("""
                SELECT pg_advisory_xact_lock(76139521, 9);
            """))
            await session.execute(text("""
                DO $$
                DECLARE
                    sequence_called BOOLEAN;
                    next_code BIGINT;
                BEGIN
                    SELECT is_called INTO sequence_called FROM certificado_codigo_seq;
                    IF NOT sequence_called THEN
                        SELECT GREATEST(
                            COALESCE(MAX((substring(codigo_verificacion FROM '-([0-9]+)$'))::BIGINT), 0) + 1,
                            1
                        ) INTO next_code
                        FROM certificado
                        WHERE codigo_verificacion ~ '^CS-[0-9]{4}-[0-9]+$';
                        PERFORM setval('certificado_codigo_seq', next_code, FALSE);
                    END IF;
                END $$;
            """))
            await session.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_certificado_codigo_verificacion
                    ON certificado (codigo_verificacion);
            """))
            await session.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_certificado_publico_estado
                    ON certificado (publico_certificado, estado_certificado);
            """))
            await session.execute(text("""
                CREATE TABLE IF NOT EXISTS historial_certificado (
                    id_historial UUID PRIMARY KEY,
                    id_certificado UUID NOT NULL
                        REFERENCES certificado (id_certificado) ON DELETE RESTRICT,
                    estado_anterior VARCHAR(50),
                    estado_nuevo VARCHAR(50) NOT NULL,
                    motivo TEXT NOT NULL,
                    id_usuario UUID,
                    fecha TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """))
            await session.execute(text("""
                CREATE TABLE IF NOT EXISTS asignacion_lider_comite (
                    id_asignacion UUID PRIMARY KEY,
                    id_usuario UUID NOT NULL REFERENCES usuario (id_usuario),
                    asignado_por UUID REFERENCES usuario (id_usuario),
                    fecha_inicio TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    fecha_fin TIMESTAMP WITHOUT TIME ZONE
                );
            """))
            # Líder por expediente (documentacion/sql_lider_por_expediente.sql),
            # ahora se aplica solo: el comité de cada expediente lo necesita.
            await session.execute(text("""
                ALTER TABLE asignacion_lider_comite
                    ADD COLUMN IF NOT EXISTS id_solicitud UUID NULL
                        REFERENCES solicitud (id_solicitud);
            """))
            await session.execute(text("""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM pg_indexes
                        WHERE tablename = 'asignacion_lider_comite'
                          AND indexname = 'uq_asignacion_lider_comite_activa'
                          AND indexdef NOT LIKE '%id_solicitud%'
                    ) THEN
                        DROP INDEX uq_asignacion_lider_comite_activa;
                    END IF;
                END $$;
            """))
            await session.execute(text("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_asignacion_lider_comite_activa
                    ON asignacion_lider_comite ((TRUE))
                    WHERE fecha_fin IS NULL AND id_solicitud IS NULL;
            """))
            await session.execute(text("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_asignacion_lider_comite_expediente_activa
                    ON asignacion_lider_comite (id_solicitud)
                    WHERE fecha_fin IS NULL AND id_solicitud IS NOT NULL;
            """))
            await session.execute(text("""
                ALTER TABLE certificado
                ADD COLUMN IF NOT EXISTS id_asignacion_lider UUID
                    REFERENCES asignacion_lider_comite (id_asignacion);
            """))
            await session.execute(text("""
                ALTER TABLE certificado
                ADD COLUMN IF NOT EXISTS id_firmante UUID
                    REFERENCES usuario (id_usuario);
            """))
            await session.execute(text("""
                ALTER TABLE certificado
                ADD COLUMN IF NOT EXISTS huella_firmante VARCHAR(128);
            """))
            await session.execute(text("""
                ALTER TABLE certificado
                ADD COLUMN IF NOT EXISTS huella_pdf VARCHAR(64);
            """))
            await session.execute(text("""
                ALTER TABLE certificado DROP CONSTRAINT IF EXISTS chk_certificado_estado;
            """))
            await session.execute(text("""
                ALTER TABLE certificado ADD CONSTRAINT chk_certificado_estado
                CHECK (TRIM(estado_certificado) IN (
                    'PENDIENTE_FIRMA', 'VIGENTE', 'SUSPENDIDO', 'CANCELADO', 'REVOCADO', 'VENCIDO'
                ));
            """))
            await session.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_certificado_asignacion_lider
                    ON certificado (id_asignacion_lider, estado_certificado);
            """))
            await session.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_historial_certificado_fecha
                    ON historial_certificado (id_certificado, fecha DESC);
            """))
            await session.execute(text("""
                CREATE TABLE IF NOT EXISTS firma_usuario (
                    id_usuario UUID PRIMARY KEY REFERENCES usuario (id_usuario),
                    hash_firma TEXT NOT NULL,
                    qr_token VARCHAR(64) NOT NULL UNIQUE,
                    intentos_fallidos INTEGER NOT NULL DEFAULT 0,
                    bloqueada_hasta TIMESTAMP WITHOUT TIME ZONE,
                    fecha_creacion TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    fecha_actualizacion TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """))
            await session.execute(text("""
                CREATE TABLE IF NOT EXISTS firma_certificado (
                    id_firma UUID PRIMARY KEY,
                    id_certificado UUID NOT NULL
                        REFERENCES certificado (id_certificado) ON DELETE RESTRICT,
                    id_usuario UUID NOT NULL REFERENCES usuario (id_usuario),
                    numero_documento VARCHAR(50) NOT NULL,
                    datos_generales TEXT NOT NULL,
                    codigo_firma VARCHAR(64) NOT NULL,
                    fecha_firma TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """))
            await session.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_firma_certificado_cert
                    ON firma_certificado (id_certificado);
            """))
            await session.commit()
            logger.info("Modulo M9 (certificados) preparado correctamente.")
        except Exception as exc:
            await session.rollback()
            logger.exception("Error al preparar el modulo M9: %s", exc)