"""Preparación persistente del registro de acciones del comité."""

from sqlalchemy import text

from core.database import AsyncSessionLocal
from core.logger import logger


async def ensure_comite_schema(session) -> None:
    await session.execute(text("""
        CREATE TABLE IF NOT EXISTS comite_accion (
            id_accion UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            id_solicitud UUID NOT NULL REFERENCES solicitud(id_solicitud) ON DELETE CASCADE,
            accion VARCHAR(50) NOT NULL,
            datos JSONB NOT NULL DEFAULT CAST('{}' AS JSONB),
            id_usuario VARCHAR(100),
            fecha TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """))
    await session.execute(text("""
        CREATE INDEX IF NOT EXISTS idx_comite_accion_solicitud_fecha
            ON comite_accion (id_solicitud, fecha DESC);
    """))
    await session.execute(text("""
        CREATE TABLE IF NOT EXISTS comite_acta (
            id_acta UUID PRIMARY KEY,
            id_solicitud UUID NOT NULL REFERENCES solicitud(id_solicitud) ON DELETE RESTRICT,
            version INTEGER NOT NULL CHECK (version > 0),
            estado VARCHAR(20) NOT NULL
                CHECK (estado IN ('GENERADA', 'FIRMADA', 'ANULADA')),
            huella_pdf VARCHAR(64) NOT NULL,
            huella_firmante VARCHAR(128),
            id_usuario_genero UUID REFERENCES usuario(id_usuario) ON DELETE SET NULL,
            id_usuario_firmante UUID REFERENCES usuario(id_usuario) ON DELETE SET NULL,
            datos JSONB NOT NULL,
            fecha_generacion TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            fecha_firma TIMESTAMP WITH TIME ZONE,
            UNIQUE (id_solicitud, version)
        );
    """))
    # Bases con la tabla de una versión anterior del módulo: no tenían
    # `datos` y exigían columnas que el código actual ya no llena
    # (contenido, archivo, hash_pdf, id_usuario_generacion). Sin esto
    # generar el acta fallaba con un error interno.
    await session.execute(text("""
        ALTER TABLE comite_acta
        ADD COLUMN IF NOT EXISTS datos JSONB NOT NULL DEFAULT CAST('{}' AS JSONB);
    """))
    await session.execute(text("""
        DO $$
        DECLARE columna TEXT;
        BEGIN
            FOREACH columna IN ARRAY ARRAY['contenido', 'archivo', 'hash_pdf', 'id_usuario_generacion'] LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema() AND table_name = 'comite_acta'
                      AND column_name = columna AND is_nullable = 'NO'
                ) THEN
                    EXECUTE format('ALTER TABLE comite_acta ALTER COLUMN %I DROP NOT NULL', columna);
                END IF;
            END LOOP;
        END $$;
    """))
    await session.execute(text("""
        ALTER TABLE comite_acta
        ADD COLUMN IF NOT EXISTS huella_pdf VARCHAR(64);
    """))
    await session.execute(text("""
        ALTER TABLE comite_acta
        ADD COLUMN IF NOT EXISTS huella_firmante VARCHAR(128);
    """))
    await session.execute(text("""
        ALTER TABLE comite_acta
        ADD COLUMN IF NOT EXISTS id_usuario_genero UUID
            REFERENCES usuario(id_usuario) ON DELETE SET NULL;
    """))
    await session.execute(text("""
        ALTER TABLE comite_acta
        ADD COLUMN IF NOT EXISTS id_usuario_firmante UUID
            REFERENCES usuario(id_usuario) ON DELETE SET NULL;
    """))
    await session.execute(text("""
        ALTER TABLE comite_acta
        ADD COLUMN IF NOT EXISTS fecha_generacion TIMESTAMP WITH TIME ZONE
            NOT NULL DEFAULT CURRENT_TIMESTAMP;
    """))
    await session.execute(text("""
        ALTER TABLE comite_acta
        ADD COLUMN IF NOT EXISTS fecha_firma TIMESTAMP WITH TIME ZONE;
    """))
    await session.execute(text("""
        CREATE INDEX IF NOT EXISTS idx_comite_acta_solicitud_version
            ON comite_acta (id_solicitud, version DESC);
    """))
    # Comité de cada expediente (03/12/2026): el Coordinador elige sus
    # miembros; el líder se guarda en asignacion_lider_comite.id_solicitud.
    await session.execute(text("""
        CREATE TABLE IF NOT EXISTS comite_expediente_miembro (
            id_miembro UUID PRIMARY KEY,
            id_solicitud UUID NOT NULL REFERENCES solicitud(id_solicitud) ON DELETE CASCADE,
            id_usuario UUID NOT NULL REFERENCES usuario(id_usuario),
            asignado_por UUID REFERENCES usuario(id_usuario) ON DELETE SET NULL,
            fecha_inicio TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            fecha_fin TIMESTAMP WITH TIME ZONE
        );
    """))
    await session.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_comite_expediente_miembro_vigente
            ON comite_expediente_miembro (id_solicitud, id_usuario)
            WHERE fecha_fin IS NULL;
    """))
    await session.execute(text("""
        CREATE INDEX IF NOT EXISTS idx_comite_expediente_miembro_usuario
            ON comite_expediente_miembro (id_usuario)
            WHERE fecha_fin IS NULL;
    """))


async def preparar_modulo_comite() -> None:
    async with AsyncSessionLocal() as session:
        try:
            await ensure_comite_schema(session)
            await session.commit()
            logger.info("Tabla de acciones del comité preparada correctamente.")
        except Exception as exc:
            await session.rollback()
            logger.exception("Error al preparar el módulo de comité: %s", exc)
            raise
