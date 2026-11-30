"""
0.6 — Plantilla de la línea base T0: `validacion/metricas.py` (PLAN_MEJORAS §4.5).

Datos sintéticos con resultados calculables a mano. Las plantillas CSV del
repositorio deben coincidir con las columnas que exige el script.
"""
import math
import statistics
from pathlib import Path

import pytest

from validacion import metricas
from validacion.metricas import COLUMNAS_CAPTURAS

PLANTILLAS = Path(__file__).resolve().parents[1] / "validacion" / "plantillas"


def fila(**valores):
    base = {c: "" for c in COLUMNAS_CAPTURAS}
    base.update(
        id_sesion="S1",
        hora_bascula_utc="2026-12-01T10:00:00Z",
        hora_captura_utc="2026-12-01T10:30:00Z",
        canal="movil_camara",
        aceptado="si",
    )
    base.update({k: str(v) for k, v in valores.items()})
    return base


def escribir(ruta, filas, sep=";", decimal="."):
    lineas = [sep.join(COLUMNAS_CAPTURAS)]
    for f in filas:
        celdas = []
        for c in COLUMNAS_CAPTURAS:
            v = f[c]
            if decimal == "," and c.endswith(("_kg", "_m", "_deg")):
                v = v.replace(".", ",")
            celdas.append(v)
        lineas.append(sep.join(celdas))
    ruta.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    return ruta


def base_movil():
    """A1 (50 kg): +10 % y −10 %; A2 (100 kg): +10 % y una captura rechazada."""
    return [
        fila(id_captura="c1", id_animal="A1", peso_bascula_kg=50, peso_estimado_kg=55, repeticion=1),
        fila(id_captura="c2", id_animal="A1", peso_bascula_kg=50, peso_estimado_kg=45, repeticion=2),
        fila(id_captura="c3", id_animal="A2", peso_bascula_kg=100, peso_estimado_kg=110),
        fila(id_captura="c4", id_animal="A2", peso_bascula_kg=100, aceptado="no", motivo_rechazo="sin cerdo"),
    ]


def validas(filas):
    capturas, errores = metricas.validar(filas)
    assert errores == []
    return capturas


def test_metricas_basicas_calculadas_a_mano():
    m = metricas.metricas_canal(validas(base_movil()), "movil_camara", bootstrap=200, semilla=0)

    assert (m.n_validas, m.n_aceptadas, m.n_animales) == (4, 3, 2)
    assert m.cobertura == pytest.approx(75.0)
    assert m.mae == pytest.approx(20 / 3)
    assert m.mape == pytest.approx(10.0)
    assert m.p90 == pytest.approx(10.0)
    assert m.sesgo == pytest.approx(10 / 3)
    assert m.rmse == pytest.approx(math.sqrt(50))
    dif = [5, -5, 10]
    de = statistics.stdev(dif)
    assert m.ba_sesgo == pytest.approx(10 / 3)
    assert (m.ba_inferior, m.ba_superior) == pytest.approx((10 / 3 - 1.96 * de, 10 / 3 + 1.96 * de))


def test_sesgo_y_mape_por_banda():
    m = metricas.metricas_canal(validas(base_movil()), "movil_camara", bootstrap=0, semilla=0)
    bandas = {b.banda: b for b in m.bandas}
    assert set(bandas) == {"40–60", "100–120"}
    assert (bandas["40–60"].n, bandas["40–60"].sesgo, bandas["40–60"].mape) == (2, pytest.approx(0), pytest.approx(10))
    assert (bandas["100–120"].n, bandas["100–120"].sesgo) == (1, pytest.approx(10))


@pytest.mark.parametrize(
    ("peso", "banda"),
    [(20, "20–40"), (39.9, "20–40"), (40, "40–60"), (120, "100–120"), (19.9, metricas.FUERA_DE_BANDA),
     (120.5, metricas.FUERA_DE_BANDA)],
)
def test_banda_de(peso, banda):
    assert metricas.banda_de(peso) == banda


def test_repetibilidad_agrupa_misma_condicion():
    m = metricas.metricas_canal(validas(base_movil()), "movil_camara", bootstrap=0, semilla=0)
    # A1: 55 y 45 en la misma condición → CV = stdev / media; A2 tiene una sola aceptada.
    assert m.repetibilidad.grupos == 1
    assert m.repetibilidad.media == pytest.approx(100 * statistics.stdev([55, 45]) / 50)


def test_invariancia_a_la_distancia_con_resto_fijo():
    filas = [
        fila(id_captura="d1", id_animal="A3", canal="web_upload", peso_bascula_kg=60, peso_estimado_kg=60,
             distancia_m=1.2, orientacion="horizontal"),
        fila(id_captura="d2", id_animal="A3", canal="web_upload", peso_bascula_kg=60, peso_estimado_kg=60,
             distancia_m=1.2, orientacion="horizontal"),
        fila(id_captura="d3", id_animal="A3", canal="web_upload", peso_bascula_kg=60, peso_estimado_kg=66,
             distancia_m=2.0, orientacion="horizontal"),
        # Otra orientación: grupo distinto, con un solo nivel de distancia → no cuenta.
        fila(id_captura="d4", id_animal="A3", canal="web_upload", peso_bascula_kg=60, peso_estimado_kg=90,
             distancia_m=2.0, orientacion="vertical"),
    ]
    m = metricas.metricas_canal(validas(filas), "web_upload", bootstrap=0, semilla=0)
    d = m.invariancia["distancia"]
    assert d.grupos == 1
    assert d.media == pytest.approx(100 * 6 / 63)
    # Orientación: a 2.0 m hay horizontal (66) y vertical (90).
    o = m.invariancia["orientacion"]
    assert (o.grupos, o.maximo) == (1, pytest.approx(100 * 24 / 78))


def test_bootstrap_determinista_y_por_animal():
    capturas = validas(base_movil())
    a = metricas.metricas_canal(capturas, "movil_camara", bootstrap=500, semilla=7).mape_ic
    b = metricas.metricas_canal(capturas, "movil_camara", bootstrap=500, semilla=7).mape_ic
    assert a == b
    # Todos los |e| valen 10 %: cualquier remuestreo da MAPE = 10 %.
    assert a == pytest.approx((10.0, 10.0))
    assert metricas.ic_mape_bootstrap({"A1": [0.1]}, 500, 0) is None


def test_bootstrap_remuestrea_animales_no_capturas():
    # A1 aporta 4 capturas con |e| = 0; A2 una con |e| = 0.2. Por animal, cada remuestreo da
    # 0 %, 4 % o 20 % (A2 dos veces, prob. 1/4), así que el percentil 97.5 es 20 %. Si se
    # remuestrearan las 5 capturas, 20 % exigiría sacar A2 cinco veces (prob. 1/3125).
    errores = {"A1": [0.0] * 4, "A2": [0.2]}
    bajo, alto = metricas.ic_mape_bootstrap(errores, 2000, 0)
    assert bajo == pytest.approx(0.0)
    assert alto == pytest.approx(20.0)


def test_rechazo_correcto_y_escenas_sin_bascula():
    filas = base_movil() + [
        fila(id_captura="r1", id_animal="A1", escena_rechazo="sin_marcador", aceptado="si", peso_estimado_kg=147,
             hora_bascula_utc="", hora_captura_utc=""),
        fila(id_captura="r2", id_animal="A1", escena_rechazo="sin_marcador", aceptado="no",
             hora_bascula_utc="", hora_captura_utc=""),
    ]
    capturas = validas(filas)
    assert metricas.rechazo_correcto(capturas) == [("movil_camara", "sin_marcador", 2, 1)]
    # Las escenas de rechazo no cuentan para precisión ni cobertura.
    m = metricas.metricas_canal(capturas, "movil_camara", bootstrap=0, semilla=0)
    assert (m.n_validas, m.mape) == (4, pytest.approx(10.0))


@pytest.mark.parametrize(("sep", "decimal"), [(";", ","), (";", "."), (",", ".")])
def test_lectura_acepta_separadores_y_decimales(tmp_path, sep, decimal):
    filas = [dict(f) for f in base_movil()]
    filas[0]["peso_bascula_kg"], filas[0]["peso_estimado_kg"] = "50.5", "55.55"
    ruta = escribir(tmp_path / "capturas.csv", filas, sep=sep, decimal=decimal)
    capturas, errores = metricas.validar(metricas.leer_csv(ruta))
    assert errores == []
    assert capturas[0].peso_real == pytest.approx(50.5)
    assert capturas[0].peso_est == pytest.approx(55.55)


def test_lectura_tolera_bom_de_excel(tmp_path):
    ruta = escribir(tmp_path / "capturas.csv", base_movil())
    ruta.write_bytes(b"\xef\xbb\xbf" + ruta.read_bytes())
    assert len(validas(metricas.leer_csv(ruta))) == 4


@pytest.mark.parametrize(
    ("cambios", "mensaje"),
    [
        ({"canal": "tablet"}, "`canal` inválido"),
        ({"hora_captura_utc": "2026-12-01T11:30:01Z"}, "separadas 90 min"),
        ({"hora_bascula_utc": ""}, "`hora_bascula_utc` vacío"),
        ({"hora_bascula_utc": "ayer"}, "no es ISO 8601"),
        ({"peso_estimado_kg": ""}, "`aceptado`=si pero `peso_estimado_kg` vacío"),
        ({"peso_bascula_kg": ""}, "`peso_bascula_kg` vacío"),
        ({"peso_bascula_kg": "cincuenta"}, "no es un número"),
        ({"peso_bascula_kg": "0"}, "fuera de rango"),
        ({"aceptado": "quizas"}, "debe ser si/no"),
        ({"repeticion": "6"}, "entero de 1 a 5"),
        ({"escena_rechazo": "lluvia"}, "`escena_rechazo` inválida"),
        ({"id_animal": ""}, "`id_animal` vacío"),
    ],
)
def test_validacion_rechaza_filas_mal_llenadas(cambios, mensaje):
    filas = base_movil()
    filas[0].update(cambios)
    capturas, errores = metricas.validar(filas)
    assert len(capturas) == 3
    assert any(e.startswith("fila 2:") and mensaje in e for e in errores), errores


def test_validacion_id_captura_repetido():
    filas = base_movil()
    filas[1]["id_captura"] = "c1"
    _, errores = metricas.validar(filas)
    assert errores == ["fila 3: `id_captura` repetido (fila 2)"]


def test_validacion_columnas_faltantes():
    filas = [{k: v for k, v in fila(id_captura="c1").items() if k != "canal"}]
    capturas, errores = metricas.validar(filas)
    assert capturas == [] and errores == ["faltan columnas: canal"]


def test_plantillas_coinciden_con_el_script():
    capturas = (PLANTILLAS / "capturas.csv").read_text(encoding="utf-8").splitlines()
    assert capturas == [";".join(COLUMNAS_CAPTURAS)]
    sesiones = (PLANTILLAS / "sesiones.csv").read_text(encoding="utf-8").splitlines()
    assert len(sesiones) == 1 and sesiones[0].startswith("id_sesion;")
    assert metricas.validar(metricas.leer_csv(PLANTILLAS / "capturas.csv")) == (
        [], ["el archivo no tiene filas de datos"])


def test_main_genera_informe_y_codigos_de_salida(tmp_path, capsys):
    ok = escribir(tmp_path / "ok.csv", base_movil())
    assert metricas.main([str(ok), "--bootstrap", "100"]) == 0
    salida = capsys.readouterr().out
    assert "## Canal `movil_camara`" in salida
    assert "| MAPE (IC 95 %) | 10.0 % (10.0–10.0 %) |" in salida
    assert "| Cobertura | 75.0 % | ≥ 85 % | no |" in salida

    filas = base_movil()
    filas[3]["canal"] = "tablet"
    con_error = escribir(tmp_path / "error.csv", filas)
    assert metricas.main([str(con_error), "--bootstrap", "0"]) == 1
    salida = capsys.readouterr()
    assert "## Filas excluidas por errores" in salida.out
    assert "1 problema(s) de validación en 1 fila(s)" in salida.err

    vacio = tmp_path / "vacio.csv"
    vacio.write_text(";".join(COLUMNAS_CAPTURAS) + "\n", encoding="utf-8")
    assert metricas.main([str(vacio)]) == 2
