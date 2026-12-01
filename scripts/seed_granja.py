"""Dataset de demostración. Ejecutar desde la raíz del backend como módulo.

    python -m scripts.seed_granja --purgar

La purga y la carga operativa se confirman en una sola transacción. Las cuentas
ajenas a la demo se conservan. Las tres contraseñas se solicitan sin eco o se
leen de DEMO_ADMIN_PASSWORD, DEMO_VET_PASSWORD y DEMO_OPERARIO_PASSWORD.
"""

import argparse
import asyncio
import json
import os
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from getpass import getpass
from uuid import uuid4
from zoneinfo import ZoneInfo

import asyncpg
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.security import get_password_hash_async
from app.schemas.user import PASSWORD_MAX_LENGTH, PASSWORD_MIN_LENGTH

BOGOTA = ZoneInfo("America/Bogota")

CUENTAS = (
    ("demo@porcitech.com", "administrador", "DEMO_ADMIN_PASSWORD", "Sandra", "Vargas"),
    ("veterinaria.demo@porcitech.com", "veterinario", "DEMO_VET_PASSWORD", "Lucía", "Méndez"),
    ("operario.demo@porcitech.com", "operario", "DEMO_OPERARIO_PASSWORD", "Diego", "Quintero"),
)

PURGA = """
TRUNCATE registro_pesos_idempotencia, registro_pesos,
    alimentacion_raciones, alimentacion_planes, reproduccion_destetes,
    reproduccion_partos, reproduccion_servicios, sanidad_tratamientos,
    ejecucion_bioseguridad, protocolos_bioseguridad, movimientos_inventario,
    inventario_lotes, inventario_items, inventario_categorias,
    corrales_ciclos_sanitarios, animales, corrales RESTART IDENTITY CASCADE
"""

CORRALES = (
    ("ENG-01", "engorde", 10, "Finalización y pesajes de demostración"),
    ("ENG-02", "engorde", 8, "Engorde intermedio"),
    ("LEV-01", "levante", 10, "Lote de crecimiento"),
    ("MAT-01", "maternidad", 8, "Parideras y lechones lactantes"),
    ("GES-01", "gestacion", 5, "Hembras con gestación confirmada"),
    ("DES-01", "destete", 8, "Transición posdestete"),
)

# Edad y pesos expresados con respecto a la fecha de referencia.
# El peso final y la ganancia diaria definen cada serie; los corrales comparten
# fechas de control para que su GMD compare el mismo grupo en cada medición.
ANIMALES = (
    ("Titán", "macho", "Pietrain x Duroc", "ENG-01", 196, "engorde", 119.20, .81),
    ("Aurora", "hembra", "Pietrain x Duroc", "ENG-01", 202, "engorde", 120.50, .78),
    ("Relámpago", "macho", "Landrace x Yorkshire", "LEV-01", 76, "levante", 31.80, .51),
    ("Trueno", "macho", "Duroc", "ENG-01", 190, "engorde", 115.60, .79),
    ("Ámbar", "hembra", "Large White", "ENG-01", 193, "engorde", 113.70, .76),
    ("Bambú", "macho", "Pietrain x Duroc", "ENG-01", 187, "engorde", 111.80, .80),
    ("Canela", "hembra", "Duroc", "ENG-02", 165, "engorde", 91.70, .74),
    ("Canelo", "macho", "Pietrain x Duroc", "ENG-02", 172, "engorde", 96.30, .80),
    ("Niebla", "hembra", "Large White", "ENG-02", 170, "engorde", 93.40, .77),
    ("Brisa", "hembra", "Duroc", "LEV-01", 79, "levante", 33.10, .49),
    ("Cobre", "macho", "Pietrain x Duroc", "LEV-01", 83, "levante", 34.40, .53),
    ("Chispa", "hembra", "Landrace x Yorkshire", "LEV-01", 74, "levante", 30.60, .47),
    ("Laurel", "macho", "Large White", "LEV-01", 80, "levante", 32.90, .50),
    ("Mora", "hembra", "Landrace x Yorkshire", "MAT-01", 608, "activo", 205.00, -.20),
    ("Alba", "hembra", "Large White", "MAT-01", 579, "activo", 196.20, -.15),
    ("Luna", "hembra", "Landrace x Yorkshire", "GES-01", 674, "gestacion", 224.80, .34),
    ("Oliva", "hembra", "Large White", "GES-01", 512, "gestacion", 214.60, .38),
    ("Miel", "hembra", "Large White", "DES-01", 39, "precebo", 11.70, .30),
    ("Pipo", "macho", "Large White", "DES-01", 39, "precebo", 12.40, .34),
    ("Nuez", "hembra", "Large White", "DES-01", 39, "precebo", 11.25, .29),
    ("Lirio", "hembra", "Landrace x Yorkshire", "MAT-01", 19, "lactante", 5.00, .22),
    ("Tizón", "macho", "Landrace x Yorkshire", "MAT-01", 19, "lactante", 5.35, .24),
)

DIAS_CONTROL = {
    "ENG-01": (72, 60, 48, 36, 25, 16, 8),
    "ENG-02": (61, 50, 40, 30, 20, 10, 2),
    "LEV-01": (42, 35, 28, 21, 14, 8),
    "MAT-01": (18, 14, 10, 6, 2),
    "GES-01": (70, 56, 42, 28, 14, 1),
    "DES-01": (11, 9, 7, 4, 1),
}

# SKU, categoría, descripción, unidad, saldo final, mínimo y costo en COP.
INSUMOS = (
    ("ALI-PRE", "alimentos", "Concentrado pre-iniciador", "kg", 18, 25, 5100),
    ("ALI-LEV", "alimentos", "Concentrado de levante", "kg", 72, 25, 3500),
    ("ALI-ENG", "alimentos", "Concentrado de engorde", "kg", 85, 50, 2950),
    ("ALI-GES", "alimentos", "Concentrado de gestación", "kg", 64, 25, 3200),
    ("ALI-LAC", "alimentos", "Concentrado de lactancia", "kg", 54, 25, 3800),
    ("VAC-PPC", "biologicos", "Vacuna Peste Porcina Clásica", "dosis", 24, 12, 2500),
    ("VAC-PCV", "biologicos", "Vacuna Circovirus porcino", "dosis", 5, 6, 9200),
    ("VAC-MYC", "biologicos", "Vacuna Mycoplasma hyopneumoniae", "dosis", 19, 8, 8600),
    ("MED-DES", "medicamentos", "Antiparasitario veterinario", "dosis", 15, 5, 3400),
    ("SUP-VIT", "medicamentos", "Complejo vitamínico", "dosis", 16, 6, 2400),
    ("BIO-DES", "bioseguridad", "Desinfectante de pediluvios", "L", 9, 3, 16800),
)

# Corral, alimento, fase y kg diarios por animal que recibe concentrado.
DIETAS = (
    ("ENG-01", "ALI-ENG", "Ceba", "2.48", 5),
    ("ENG-02", "ALI-ENG", "Ceba", "2.25", 3),
    ("LEV-01", "ALI-LEV", "Levante", "1.18", 5),
    ("MAT-01", "ALI-LAC", "Lactancia", "5.20", 2),
    ("GES-01", "ALI-GES", "Gestación", "2.55", 2),
    ("DES-01", "ALI-PRE", "Pre-iniciador", "0.48", 3),
)

SANIDAD = (
    # Arete, SKU, tipo de evento, días desde aplicación, días hasta refuerzo, retiro.
    (10, "VAC-PPC", "vacuna", 20, None, 0),
    (11, "VAC-PPC", "vacuna", 20, None, 0),
    (18, "VAC-PCV", "vacuna", 15, 3, 0),
    (19, "VAC-PCV", "vacuna", 15, 3, 0),
    (20, "VAC-MYC", "vacuna", 17, 4, 0),
    (3, "VAC-MYC", "vacuna", 24, None, 0),
    (7, "MED-DES", "desparasitacion", 4, None, 12),
    (8, "MED-DES", "desparasitacion", 4, None, 12),
    (15, "SUP-VIT", "tratamiento", 9, None, 0),
)


def dia(base, dias):
    return base + timedelta(days=dias)


def en_utc(base, dias, hora):
    return datetime.combine(dia(base, dias), time(hora), BOGOTA).astimezone(timezone.utc)


async def sembrar_usuarios(db, hashes, fecha):
    usuarios = {}
    for (email, rol, _, nombre, apellido), password_hash in zip(CUENTAS, hashes, strict=True):
        usuario = await db.fetchval(
            """
            INSERT INTO usuarios (email, rol, nombre, apellido, password_hash, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $6)
            ON CONFLICT (email) DO UPDATE SET password_hash = EXCLUDED.password_hash
            WHERE usuarios.rol = EXCLUDED.rol AND usuarios.activo AND usuarios.deleted_at IS NULL
            RETURNING id
            """,
            email, rol, nombre, apellido, password_hash, fecha,
        )
        if usuario is None:
            raise SystemExit(f"La cuenta {email} ya existe con otro rol o está inactiva.")
        usuarios[rol] = usuario
    return usuarios


async def sembrar_animales_y_pesos(db, base, corrales):
    animales = {}
    pesos = []
    metodo_por_control = (
        "bascula_digital", "manual", "vision_ai", "bascula_digital",
        "vision_ai", "manual", "bascula_digital",
    )
    for numero, (alias, sexo, raza, codigo, edad, estado, peso_final, gmd) in enumerate(ANIMALES, 1):
        controles = DIAS_CONTROL[codigo]
        arete = f"POR-{base.year}-{numero:03}"
        alta = en_utc(base, -min(edad, 75), 6)
        madre = animales[15] if 18 <= numero <= 20 else animales[14] if numero >= 21 else None
        animal = await db.fetchval(
            """
            INSERT INTO animales (codigo_arete, codigo_qr, nombre_alias, sexo, raza,
                fecha_nacimiento, estado, corral_id, id_madre, created_at, updated_at)
            VALUES ($1, $1, $2, $3, $4, $5, $6, $7, $8, $9, $9) RETURNING id
            """,
            arete, alias, sexo, raza, dia(base, -edad), estado, corrales[codigo], madre, alta,
        )
        animales[numero] = animal
        for indice, dias_atras in enumerate(controles):
            peso = round(peso_final - (dias_atras - controles[-1]) * gmd, 2)
            metodo = metodo_por_control[indice]
            if estado == "lactante":
                metodo = "bascula_digital"
            vision = metodo == "vision_ai"
            tiempo = en_utc(base, -dias_atras, 8)
            largo = round(27 * (peso / 10) ** (1 / 3), 1)
            ancho = round(largo * .45, 1)
            fuente = "movil_n1" if indice == 2 else "web_upload"
            pesos.append((
                tiempo, uuid4(), animal, corrales[codigo], peso, metodo, uuid4(),
                .95 if vision else None, round(largo * ancho * .78, 1) if vision else None,
                largo if vision else None, ancho if vision else None,
                json.dumps({"x_min": 145, "y_min": 90, "x_max": 780, "y_max": 440}) if vision else None,
                "aruco_en_vivo" if vision else None,
                "alomorfico_huxley" if vision else None,
                fuente if vision else None, "cenital" if vision else None,
                "yolo-desconocido+huxley" if vision else None,
                json.dumps({"escala_medida": True, "aruco_detectado": True, "aruco_id": 0,
                            "tamano_marcador_cm": 12, "demo": True}) if vision else None,
            ))
    await db.executemany(
        """
        INSERT INTO registro_pesos (tiempo, id_registro, id_cerdo, corral_id,
            peso_kg, metodo, id_local, created_at, confianza_ia, area_cm2, largo_cm, ancho_cm,
            bbox, metodo_calibracion, algoritmo_peso, fuente_captura, angulo_vista,
            version_modelo, metadatos_captura)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $1, $8, $9, $10, $11, $12, $13, $14,
            $15, $16, $17, $18)
        """,
        pesos,
    )
    await db.execute("""
        INSERT INTO registro_pesos_idempotencia (id_local, id_registro, tiempo, id_cerdo, created_at)
        SELECT id_local, id_registro, tiempo, id_cerdo, created_at FROM registro_pesos
    """)
    await db.execute("""
        UPDATE animales a SET peso_actual_kg = p.peso_kg
        FROM (
            SELECT DISTINCT ON (id_cerdo) id_cerdo, peso_kg FROM registro_pesos
            ORDER BY id_cerdo, tiempo DESC
        ) p WHERE p.id_cerdo = a.id
    """)
    return animales, len(pesos)


async def sembrar_inventario_y_consumo(db, base, corrales, animales, usuarios):
    admin, operario = usuarios["administrador"], usuarios["operario"]
    veterinario = usuarios["veterinario"]
    compra = en_utc(base, -30, 8)
    categorias = {}
    for codigo, nombre, color in (
        ("alimentos", "Alimentos balanceados", "green"),
        ("biologicos", "Vacunas y biológicos", "blue"),
        ("medicamentos", "Medicamentos y suplementos", "purple"),
        ("bioseguridad", "Bioseguridad", "orange"),
    ):
        categorias[codigo] = await db.fetchval(
            "INSERT INTO inventario_categorias (codigo, nombre, color, created_at) VALUES ($1,$2,$3,$4) RETURNING id",
            codigo, nombre, color, compra,
        )

    raciones = defaultdict(list)
    for codigo, sku, fase, consumo, cabezas in DIETAS:
        dias = 10 if codigo == "DES-01" else 21
        for atraso in range(dias, 0, -1):
            raciones[sku].append((corrales[codigo], fase, Decimal(consumo) * cabezas, en_utc(base, -atraso, 7)))

    sanitarios = Counter(sku for _, sku, *_ in SANIDAD)
    items = {}
    movimientos = []
    for sku, categoria, nombre, unidad, saldo, minimo, costo in INSUMOS:
        cantidad_inicial = saldo + sanitarios[sku] + sum(r[2] for r in raciones[sku])
        if sku == "BIO-DES":
            cantidad_inicial += 3
        item = await db.fetchval(
            """
            INSERT INTO inventario_items (categoria_id, codigo_sku, nombre, unidad_medida,
                stock_actual, stock_minimo, costo_unitario, ubicacion_bodega, created_at, updated_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$9) RETURNING id
            """,
            categorias[categoria], sku, nombre, unidad, saldo, minimo, costo,
            "Refrigerador sanitario" if categoria == "biologicos" else "Bodega de insumos", compra,
        )
        numero_lote = f"DEMO-{base:%y%m}-{sku}"
        lote = await db.fetchval(
            """
            INSERT INTO inventario_lotes (item_id, numero_lote, fecha_fabricacion, fecha_vencimiento,
                cantidad_inicial, cantidad_disponible, created_at, updated_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$7) RETURNING id
            """,
            item, numero_lote, dia(base, -59), dia(base, 21 if sku == "VAC-PCV" else 90),
            cantidad_inicial, saldo, compra,
        )
        items[sku] = (item, lote, numero_lote, costo, nombre)
        movimientos.append((item, lote, "entrada_compra", cantidad_inicial, costo, admin, compra,
                            "Recepción de compra", None, None))
        for corral, fase, cantidad, fecha in raciones[sku]:
            racion = await db.fetchval(
                """
                INSERT INTO alimentacion_raciones (corral_id, alimento_item_id, operario_id,
                    fase_alimentacion, cantidad_kg, fecha_suministro, costo_total, created_at, updated_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$6,$6) RETURNING id
                """,
                corral, item, operario, fase, cantidad, fecha, cantidad * costo,
            )
            movimientos.append((item, lote, "salida_consumo", cantidad, costo, operario, fecha,
                                "Ración diaria", "alimentacion", racion))

    for codigo, sku, fase, consumo, _ in DIETAS:
        await db.execute(
            """
            INSERT INTO alimentacion_planes (nombre, fase_alimentacion, corral_id,
                alimento_item_id, cantidad_kg_por_animal, frecuencia_diaria, creado_por, created_at, updated_at)
            VALUES ($1,$2,$3,$4,$5,2,$6,$7,$7)
            """,
            f"Ración de {fase.lower()} · {codigo}", fase, corrales[codigo],
            items[sku][0], Decimal(consumo), veterinario, compra,
        )

    for numero, sku, tipo, atraso, refuerzo, retiro in SANIDAD:
        item, lote, numero_lote, costo, nombre = items[sku]
        fecha = en_utc(base, -atraso, 10)
        tratamiento = await db.fetchval(
            """
            INSERT INTO sanidad_tratamientos (animal_id, corral_id, veterinario_id, medicamento_id,
                lote_inventario_id, lote_biologico, tipo_evento, producto_nombre, unidad_dosis, dosis,
                tiempo_retiro_dias, fecha_tratamiento, fecha_proxima_dosis, observaciones, created_at, updated_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'dosis',1,$9,$10,$11,$12,$10,$10) RETURNING id
            """,
            animales[numero], corrales[ANIMALES[numero - 1][3]], veterinario,
            item, lote, numero_lote, tipo, nombre, retiro, fecha,
            dia(base, refuerzo) if refuerzo is not None else None,
            "Aplicación registrada; refuerzo pendiente." if refuerzo is not None else "Aplicación registrada.",
        )
        movimientos.append((item, lote, "salida_consumo", 1, costo, veterinario, fecha,
                            "Aplicación sanitaria", "sanidad", tratamiento))

    item, lote, _, costo, _ = items["BIO-DES"]
    for atraso in (18, 11, 4):
        movimientos.append((item, lote, "salida_consumo", 1, costo, operario,
                            en_utc(base, -atraso, 6), "Recambio de pediluvios", None, None))
    await db.executemany(
        """
        INSERT INTO movimientos_inventario (item_id, lote_inventario_id, tipo_movimiento,
            cantidad, costo_unitario, usuario_id, fecha_movimiento, motivo, referencia_modulo,
            referencia_id, created_at, updated_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$7,$7)
        """,
        movimientos,
    )


async def sembrar_reproduccion(db, base, corrales, animales, usuarios):
    vet = usuarios["veterinario"]
    operario = usuarios["operario"]
    partos = {}
    # Un servicio porcino dura 114 días. Los servicios empiezan antes del
    # historial de pesajes para que partos y próximas fechas sean coherentes.
    for numero, fecha_parto, tipo, pajilla in (
        (14, -19, "inseminacion_artificial", "SEM-LY-041"),
        (15, -39, "monta_natural", None),
        (16, 3, "inseminacion_artificial", "SEM-LY-087"),
        (17, 6, "inseminacion_artificial", "SEM-LW-029"),
    ):
        servicio = await db.fetchval(
            """
            INSERT INTO reproduccion_servicios (hembra_id, tecnico_id, tipo_servicio,
                codigo_pajilla_macho, fecha_servicio, estado_confirmacion, fecha_diagnostico,
                observaciones, created_at, updated_at)
            VALUES ($1,$2,$3,$4,$5,'positiva',$6,$7,$8,$8) RETURNING id
            """,
            animales[numero], vet, tipo, pajilla, dia(base, fecha_parto - 114),
            dia(base, fecha_parto - 84),
            "Gestación confirmada; servicio con reproductor externo." if pajilla is None else "Gestación confirmada.",
            en_utc(base, fecha_parto - 84, 10),
        )
        if fecha_parto < 0:
            fecha = en_utc(base, fecha_parto, 5)
            partos[numero] = await db.fetchval(
                """
                INSERT INTO reproduccion_partos (servicio_id, hembra_id, corral_maternidad_id,
                    atendido_por, fecha_parto, numero_parto, nacidos_vivos, nacidos_muertos,
                    peso_camada_total_kg, observaciones, created_at, updated_at)
                VALUES ($1,$2,$3,$4,$5,2,$6,1,$7,'Camada activa al primer control.',$5,$5) RETURNING id
                """,
                servicio, animales[numero], corrales["MAT-01"], operario, fecha,
                11 if numero == 14 else 10, Decimal("16.10") if numero == 14 else Decimal("14.80"),
            )
    await db.execute(
        """
        INSERT INTO reproduccion_destetes (parto_id, hembra_id, corral_destino_id,
            operario_id, fecha_destete, lechones_destetados, peso_total_kg, dias_lactancia,
            observaciones, created_at, updated_at)
        VALUES ($1,$2,$3,$4,$5,9,75.60,28,'Traslado a destete; lote agrupado por tamaño.',$6,$6)
        """,
        partos[15], animales[15], corrales["DES-01"], operario, dia(base, -11), en_utc(base, -11, 6),
    )


async def sembrar_bioseguridad(db, base, corrales, operario):
    for codigo, tipo, tarea, frecuencia in (
        ("BIO-01", "operacional", "Control de pediluvio y registro de ingreso", "diaria"),
        ("BIO-02", "estructural", "Verificación de mallas y barreras", "semanal"),
        ("BIO-03", "operacional", "Limpieza de bebederos de maternidad", "diaria"),
    ):
        protocolo = await db.fetchval(
            """
            INSERT INTO protocolos_bioseguridad (codigo, tipo_protocolo, tarea, frecuencia, created_at, updated_at)
            VALUES ($1,$2,$3,$4,$5,$5) RETURNING id
            """,
            codigo, tipo, tarea, frecuencia, en_utc(base, -75, 6),
        )
        for atraso in (18, 11, 4):
            await db.execute(
                """
                INSERT INTO ejecucion_bioseguridad (protocolo_id, operario_id, corral_id, fecha_registro,
                    estado, observaciones, created_at, updated_at)
                VALUES ($1,$2,$3,$4,'completado','Control conforme.',$4,$4)
                """,
                protocolo, operario, corrales["MAT-01"] if codigo == "BIO-03" else None,
                en_utc(base, -atraso, 6),
            )

    ocupacion = Counter(fila[3] for fila in ANIMALES)
    for codigo, corral in corrales.items():
        entrada = min(-max(DIAS_CONTROL[codigo]), -19 if codigo == "MAT-01" else 0)
        await db.execute(
            """
            INSERT INTO corrales_ciclos_sanitarios (corral_id, codigo_lote, fecha_entrada, cantidad_animales,
                desinfeccion_verificada, responsable_id, created_at, updated_at)
            VALUES ($1,$2,$3,$4,true,$5,$6,$6)
            """,
            corral, f"DEMO-{codigo}", dia(base, entrada), ocupacion[codigo],
            operario, en_utc(base, entrada, 6),
        )


async def sembrar(base, hashes):
    url = make_url(settings.DATABASE_URL).set(drivername="postgresql")
    db = await asyncpg.connect(url.render_as_string(hide_password=False))
    try:
        async with db.transaction():
            await db.execute("SET LOCAL lock_timeout = '10s'")
            # Serializa dos ejecuciones simultáneas de la semilla.
            await db.execute("SELECT pg_advisory_xact_lock(4162026)")
            usuarios = await sembrar_usuarios(db, hashes, en_utc(base, -76, 6))
            await db.execute(PURGA)
            corrales = {}
            for codigo, fase, capacidad, descripcion in CORRALES:
                corrales[codigo] = await db.fetchval(
                    """
                    INSERT INTO corrales (codigo, fase, capacidad_maxima, descripcion, fecha_inicio,
                        created_at, updated_at) VALUES ($1,$2,$3,$4,$5,$6,$6) RETURNING id
                    """,
                    codigo, fase, capacidad, descripcion, dia(base, -75), en_utc(base, -75, 6),
                )
            animales, pesajes = await sembrar_animales_y_pesos(db, base, corrales)
            await sembrar_inventario_y_consumo(db, base, corrales, animales, usuarios)
            await sembrar_reproduccion(db, base, corrales, animales, usuarios)
            await sembrar_bioseguridad(db, base, corrales, usuarios["operario"])

        print(f"Siembra confirmada: {len(usuarios)} usuarios demo, {len(corrales)} corrales, "
              f"{len(animales)} animales y {pesajes} pesajes.")
        # TimescaleDB requiere esta actualización fuera de la transacción de carga.
        # Refrescar todo el rango cubre los pesajes de más de 30 días y elimina agregados previos.
        try:
            await db.execute("CALL refresh_continuous_aggregate('cagg_pesos_diarios_corral', NULL, NULL)")
        except asyncpg.PostgresError as exc:
            raise SystemExit(f"Siembra confirmada. Falló el refresco de la vista de GMD ({exc.sqlstate}).") from None
    finally:
        await db.close()


async def leer_hashes():
    hashes = []
    for email, _, variable, *_ in CUENTAS:
        password = os.environ.get(variable) or getpass(f"Contraseña demo de {email}: ")
        if not PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH or len(password.encode()) > 72:
            raise SystemExit(f"Contraseña inválida para {email}: mínimo {PASSWORD_MIN_LENGTH} caracteres y máximo 72 bytes.")
        hashes.append(await get_password_hash_async(password))
    return hashes


async def main():
    parser = argparse.ArgumentParser(description="Cargar una granja porcina ficticia para demostración.")
    parser.add_argument("--purgar", action="store_true", help="Reemplazar todos los datos operativos de la base configurada.")
    parser.add_argument("--fecha", type=date.fromisoformat, help="Fecha de referencia (por defecto, hoy en Bogotá).")
    args = parser.parse_args()
    if not args.purgar:
        parser.print_help()
        return
    hoy = datetime.now(BOGOTA).date()
    if args.fecha and args.fecha > hoy:
        parser.error("--fecha debe ser hoy o una fecha pasada en America/Bogota.")
    url = make_url(settings.DATABASE_URL)
    print(f"Destino: {url.host}:{url.port or 5432}/{url.database}. Se reemplazarán los datos operativos.")
    await sembrar(args.fecha or hoy, await leer_hashes())


if __name__ == "__main__":
    asyncio.run(main())
