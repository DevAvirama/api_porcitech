"""
Métricas de precisión contra báscula (PLAN_MEJORAS §4.5) a partir de `capturas.csv`.

Solo biblioteca estándar, para que corra en cualquier PC de la granja:

    python -m validacion.metricas ruta/capturas.csv > metricas_T0.md

Acepta separador `;` o `,` y decimal con punto o con coma. Las filas con errores de
validación se listan en stderr y se excluyen del cálculo (código de salida 1).
Columnas y protocolo: `validacion/LEEME.md`.
"""
from __future__ import annotations

import argparse
import csv
import io
import math
import random
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

COLUMNAS_CAPTURAS: Tuple[str, ...] = (
    # Identificación y verdad de terreno (§4.2)
    "id_sesion",
    "id_captura",
    "id_animal",
    "peso_bascula_kg",
    "hora_bascula_utc",
    "hora_captura_utc",
    "alimento_entre",
    # Condiciones de captura (§4.4)
    "canal",
    "dispositivo_o_camara",
    "resolucion",
    "focal_mm",
    "orientacion",
    "distancia_m",
    "inclinacion_deg",
    "theta_pnp_deg",
    "postura",
    "repeticion",
    "escena_rechazo",
    "altura_lomo_cm",
    # Respuesta del sistema
    "peso_estimado_kg",
    "aceptado",
    "motivo_rechazo",
    "metodo_calibracion",
    "pixels_per_cm",
    "version_pipeline",
    "version_modelo",
    "ruta_foto",
    "observaciones",
)

CANALES = ("dahua", "movil_camara", "movil_galeria", "web_upload")
ESCENAS_RECHAZO = ("solape", "borde", "sin_marcador", "termico", "inclinacion_15")
ORIENTACIONES = ("vertical", "horizontal")
POSTURAS = ("recta", "girada")
BANDAS: Tuple[Tuple[int, int], ...] = ((20, 40), (40, 60), (60, 80), (80, 100), (100, 120))
FUERA_DE_BANDA = "fuera de 20–120"
VENTANA_MAX_S = 3600  # §4.2: captura y pesaje con ≤1 h de diferencia
PESO_MAX_KG = 400.0
VALORES_SI = {"si", "sí", "s", "true", "1", "x"}
VALORES_NO = {"no", "n", "false", "0"}

# §4.6 (puerta T2). En T0 son solo referencia.
UMBRAL_MAPE = 8.0
UMBRAL_MAPE_DAHUA = 6.0
UMBRAL_P90 = 15.0
UMBRAL_SESGO = 2.0
UMBRAL_CV = 3.0
UMBRAL_DISTANCIA = 3.0
UMBRAL_ORIENTACION = 1.0
UMBRAL_INCLINACION = 2.0
UMBRAL_COBERTURA = 85.0

# Variables de condición: la repetibilidad las mantiene fijas; la invariancia varía una.
CONDICIONES = ("distancia", "inclinacion", "orientacion", "postura")


@dataclass(frozen=True)
class Captura:
    fila: int
    id_sesion: str
    id_captura: str
    id_animal: str
    canal: str
    dispositivo: str
    peso_real: Optional[float]
    peso_est: Optional[float]
    aceptado: bool
    escena: str
    distancia: Optional[float]
    inclinacion: Optional[float]
    orientacion: str
    postura: str
    repeticion: Optional[int]

    @property
    def error_rel(self) -> float:
        return (self.peso_est - self.peso_real) / self.peso_real

    def condicion(self, nombre: str):
        return getattr(self, nombre)


# --------------------------------------------------------------------------- lectura


def leer_csv(ruta: Path) -> List[Dict[str, str]]:
    """Lee el CSV detectando `;` o `,` por el encabezado (tolera BOM de Excel)."""
    texto = Path(ruta).read_text(encoding="utf-8-sig")
    encabezado = texto.splitlines()[0] if texto else ""
    separador = ";" if encabezado.count(";") >= encabezado.count(",") else ","
    lector = csv.DictReader(io.StringIO(texto), delimiter=separador)
    filas = []
    for fila in lector:
        filas.append({(k or "").strip().lower(): (v or "").strip() for k, v in fila.items()})
    return filas


def numero(texto: str) -> Optional[float]:
    t = texto.replace(" ", "").replace(",", ".")
    if not t:
        return None
    valor = float(t)
    if not math.isfinite(valor):
        raise ValueError(texto)
    return valor


def fecha_utc(texto: str) -> Optional[datetime]:
    if not texto:
        return None
    t = texto.strip().replace(" ", "T", 1)
    if t.endswith(("Z", "z")):
        t = t[:-1] + "+00:00"
    valor = datetime.fromisoformat(t)
    return valor.replace(tzinfo=timezone.utc) if valor.tzinfo is None else valor


def booleano(texto: str) -> Optional[bool]:
    t = texto.strip().lower()
    if t in VALORES_SI:
        return True
    if t in VALORES_NO:
        return False
    return None


# --------------------------------------------------------------------------- validación


def validar(filas: Sequence[Dict[str, str]]) -> Tuple[List[Captura], List[str]]:
    """Convierte filas en capturas. Devuelve (capturas válidas, errores por fila)."""
    if not filas:
        return [], ["el archivo no tiene filas de datos"]
    faltantes = [c for c in COLUMNAS_CAPTURAS if c not in filas[0]]
    if faltantes:
        return [], [f"faltan columnas: {', '.join(faltantes)}"]

    capturas: List[Captura] = []
    errores: List[str] = []
    vistos: Dict[str, int] = {}
    for indice, f in enumerate(filas):
        n = indice + 2  # línea del archivo (1 = encabezado)
        problemas: List[str] = []

        for obligatoria in ("id_sesion", "id_captura", "id_animal", "canal", "aceptado"):
            if not f[obligatoria]:
                problemas.append(f"`{obligatoria}` vacío")

        if f["id_captura"]:
            if f["id_captura"] in vistos:
                problemas.append(f"`id_captura` repetido (fila {vistos[f['id_captura']]})")
            else:
                vistos[f["id_captura"]] = n

        if f["canal"] and f["canal"] not in CANALES:
            problemas.append(f"`canal` inválido '{f['canal']}' (use {', '.join(CANALES)})")
        escena = f["escena_rechazo"].lower()
        if escena and escena not in ESCENAS_RECHAZO:
            problemas.append(f"`escena_rechazo` inválida '{escena}' (use {', '.join(ESCENAS_RECHAZO)})")
        orientacion = f["orientacion"].lower()
        if orientacion and orientacion not in ORIENTACIONES:
            problemas.append(f"`orientacion` inválida '{orientacion}'")
        postura = f["postura"].lower()
        if postura and postura not in POSTURAS:
            problemas.append(f"`postura` inválida '{postura}'")

        aceptado = booleano(f["aceptado"]) if f["aceptado"] else None
        if f["aceptado"] and aceptado is None:
            problemas.append(f"`aceptado` debe ser si/no, no '{f['aceptado']}'")
        if f["alimento_entre"] and booleano(f["alimento_entre"]) is None:
            problemas.append(f"`alimento_entre` debe ser si/no, no '{f['alimento_entre']}'")

        valores: Dict[str, Optional[float]] = {}
        for col in ("peso_bascula_kg", "peso_estimado_kg", "distancia_m", "inclinacion_deg", "repeticion"):
            try:
                valores[col] = numero(f[col])
            except ValueError:
                problemas.append(f"`{col}` no es un número: '{f[col]}'")
                valores[col] = None

        real, est = valores["peso_bascula_kg"], valores["peso_estimado_kg"]
        for col, v in (("peso_bascula_kg", real), ("peso_estimado_kg", est)):
            if v is not None and not 0 < v <= PESO_MAX_KG:
                problemas.append(f"`{col}` fuera de rango (0, {PESO_MAX_KG:g}]: {v:g}")
        if not escena and real is None:
            problemas.append("`peso_bascula_kg` vacío (obligatorio salvo en escenas de rechazo)")
        if aceptado and est is None:
            problemas.append("`aceptado`=si pero `peso_estimado_kg` vacío")

        repeticion = valores["repeticion"]
        if repeticion is not None and (repeticion != int(repeticion) or not 1 <= repeticion <= 5):
            problemas.append(f"`repeticion` debe ser un entero de 1 a 5, no {repeticion:g}")

        if not escena:
            horas = {}
            for col in ("hora_bascula_utc", "hora_captura_utc"):
                try:
                    horas[col] = fecha_utc(f[col])
                except ValueError:
                    problemas.append(f"`{col}` no es ISO 8601: '{f[col]}'")
                    horas[col] = None
                else:
                    if horas[col] is None:
                        problemas.append(f"`{col}` vacío")
            if horas["hora_bascula_utc"] and horas["hora_captura_utc"]:
                delta = abs((horas["hora_captura_utc"] - horas["hora_bascula_utc"]).total_seconds())
                if delta > VENTANA_MAX_S:
                    problemas.append(f"captura y báscula separadas {delta / 60:.0f} min (máximo 60)")

        if problemas:
            errores.extend(f"fila {n}: {p}" for p in problemas)
            continue

        capturas.append(
            Captura(
                fila=n,
                id_sesion=f["id_sesion"],
                id_captura=f["id_captura"],
                id_animal=f["id_animal"],
                canal=f["canal"],
                dispositivo=f["dispositivo_o_camara"],
                peso_real=real,
                peso_est=est,
                aceptado=bool(aceptado),
                escena=escena,
                distancia=valores["distancia_m"],
                inclinacion=valores["inclinacion_deg"],
                orientacion=orientacion,
                postura=postura,
                repeticion=int(repeticion) if repeticion is not None else None,
            )
        )
    return capturas, errores


# --------------------------------------------------------------------------- métricas


def percentil(valores: Sequence[float], p: float) -> float:
    """Percentil con interpolación lineal (equivale a `numpy.percentile` por defecto)."""
    orden = sorted(valores)
    k = (len(orden) - 1) * p / 100
    piso, techo = math.floor(k), math.ceil(k)
    if piso == techo:
        return orden[piso]
    return orden[piso] + (orden[techo] - orden[piso]) * (k - piso)


def banda_de(peso: float) -> str:
    for lo, hi in BANDAS:
        if lo <= peso < hi or (hi == BANDAS[-1][1] and peso == hi):
            return f"{lo}–{hi}"
    return FUERA_DE_BANDA


def ic_mape_bootstrap(
    errores_por_animal: Dict[str, List[float]], repeticiones: int, semilla: int
) -> Optional[Tuple[float, float]]:
    """IC 95 % del MAPE remuestreando animales (las capturas de un animal no son independientes)."""
    animales = sorted(errores_por_animal)
    if len(animales) < 2 or repeticiones < 1:
        return None
    rng = random.Random(semilla)
    medias = []
    for _ in range(repeticiones):
        muestra: List[float] = []
        for animal in rng.choices(animales, k=len(animales)):
            muestra.extend(errores_por_animal[animal])
        medias.append(100 * statistics.fmean(muestra))
    return percentil(medias, 2.5), percentil(medias, 97.5)


@dataclass
class Dispersion:
    media: Optional[float] = None
    maximo: Optional[float] = None
    grupos: int = 0


@dataclass
class MetricasBanda:
    banda: str
    n: int
    sesgo: float
    mape: float


@dataclass
class MetricasCanal:
    canal: str
    n_validas: int
    n_aceptadas: int
    n_animales: int
    cobertura: Optional[float] = None
    mae: Optional[float] = None
    mape: Optional[float] = None
    mape_ic: Optional[Tuple[float, float]] = None
    p90: Optional[float] = None
    sesgo: Optional[float] = None
    rmse: Optional[float] = None
    ba_sesgo: Optional[float] = None
    ba_inferior: Optional[float] = None
    ba_superior: Optional[float] = None
    bandas: List[MetricasBanda] = field(default_factory=list)
    repetibilidad: Dispersion = field(default_factory=Dispersion)
    invariancia: Dict[str, Dispersion] = field(default_factory=dict)


def _clave_base(c: Captura) -> tuple:
    return (c.id_sesion, c.id_animal, c.canal, c.dispositivo)


def repetibilidad(aceptadas: Iterable[Captura]) -> Dispersion:
    """CV (%) de las capturas del mismo animal, sesión, canal y condición."""
    grupos: Dict[tuple, List[float]] = defaultdict(list)
    for c in aceptadas:
        grupos[_clave_base(c) + tuple(c.condicion(v) for v in CONDICIONES)].append(c.peso_est)
    cvs = [100 * statistics.stdev(v) / statistics.fmean(v) for v in grupos.values() if len(v) >= 2]
    if not cvs:
        return Dispersion()
    return Dispersion(statistics.fmean(cvs), max(cvs), len(cvs))


def invariancia(aceptadas: Iterable[Captura], variable: str) -> Dispersion:
    """Dispersión (%) del peso medio entre niveles de `variable`, con el resto de condiciones fijas."""
    otras = [v for v in CONDICIONES if v != variable]
    grupos: Dict[tuple, Dict[object, List[float]]] = defaultdict(lambda: defaultdict(list))
    for c in aceptadas:
        nivel = c.condicion(variable)
        if nivel in (None, ""):
            continue
        grupos[_clave_base(c) + tuple(c.condicion(v) for v in otras)][nivel].append(c.peso_est)
    dispersiones = []
    for niveles in grupos.values():
        if len(niveles) < 2:
            continue
        medias = [statistics.fmean(v) for v in niveles.values()]
        dispersiones.append(100 * (max(medias) - min(medias)) / statistics.fmean(medias))
    if not dispersiones:
        return Dispersion()
    return Dispersion(statistics.fmean(dispersiones), max(dispersiones), len(dispersiones))


def metricas_canal(capturas: Sequence[Captura], canal: str, bootstrap: int, semilla: int) -> MetricasCanal:
    validas = [c for c in capturas if c.canal == canal and not c.escena]
    aceptadas = [c for c in validas if c.aceptado]
    m = MetricasCanal(
        canal=canal,
        n_validas=len(validas),
        n_aceptadas=len(aceptadas),
        n_animales=len({c.id_animal for c in aceptadas}),
    )
    if validas:
        m.cobertura = 100 * len(aceptadas) / len(validas)
    if not aceptadas:
        return m

    e = [c.error_rel for c in aceptadas]
    abs_e = [abs(x) for x in e]
    dif = [c.peso_est - c.peso_real for c in aceptadas]
    m.mae = statistics.fmean(abs(d) for d in dif)
    m.mape = 100 * statistics.fmean(abs_e)
    m.p90 = 100 * percentil(abs_e, 90)
    m.sesgo = 100 * statistics.fmean(e)
    m.rmse = math.sqrt(statistics.fmean(d * d for d in dif))
    m.ba_sesgo = statistics.fmean(dif)
    if len(dif) >= 2:
        de = statistics.stdev(dif)
        m.ba_inferior, m.ba_superior = m.ba_sesgo - 1.96 * de, m.ba_sesgo + 1.96 * de

    por_animal: Dict[str, List[float]] = defaultdict(list)
    for c, x in zip(aceptadas, abs_e):
        por_animal[c.id_animal].append(x)
    m.mape_ic = ic_mape_bootstrap(por_animal, bootstrap, semilla)

    por_banda: Dict[str, List[float]] = defaultdict(list)
    for c, x in zip(aceptadas, e):
        por_banda[banda_de(c.peso_real)].append(x)
    orden = [f"{lo}–{hi}" for lo, hi in BANDAS] + [FUERA_DE_BANDA]
    m.bandas = [
        MetricasBanda(b, len(por_banda[b]), 100 * statistics.fmean(por_banda[b]),
                      100 * statistics.fmean(abs(x) for x in por_banda[b]))
        for b in orden
        if por_banda.get(b)
    ]
    m.repetibilidad = repetibilidad(aceptadas)
    m.invariancia = {v: invariancia(aceptadas, v) for v in ("distancia", "orientacion", "inclinacion")}
    return m


def rechazo_correcto(capturas: Sequence[Captura]) -> List[Tuple[str, str, int, int]]:
    """(canal, escena, n, rechazadas) para cada escena de rechazo registrada."""
    conteo: Dict[Tuple[str, str], List[int]] = defaultdict(lambda: [0, 0])
    for c in capturas:
        if c.escena:
            conteo[(c.canal, c.escena)][0] += 1
            conteo[(c.canal, c.escena)][1] += 0 if c.aceptado else 1
    return [(canal, escena, n, r) for (canal, escena), (n, r) in sorted(conteo.items())]


# --------------------------------------------------------------------------- informe


def _f(valor: Optional[float], decimales: int = 1, sufijo: str = "") -> str:
    return "—" if valor is None else f"{valor:.{decimales}f}{sufijo}"


def _cumple(valor: Optional[float], umbral: float, minimo: bool = False) -> str:
    if valor is None:
        return "sin datos"
    ok = valor >= umbral if minimo else valor <= umbral
    return "sí" if ok else "no"


def comparar_umbrales(m: MetricasCanal) -> List[Tuple[str, str, str, str]]:
    umbral_mape = UMBRAL_MAPE_DAHUA if m.canal == "dahua" else UMBRAL_MAPE
    sesgos = [abs(m.sesgo)] if m.sesgo is not None else []
    sesgos += [abs(b.sesgo) for b in m.bandas]
    peor_sesgo = max(sesgos) if sesgos else None
    filas = [
        ("MAPE", _f(m.mape, sufijo=" %"), f"≤ {umbral_mape:g} %", _cumple(m.mape, umbral_mape)),
        ("P90 de \\|e\\|", _f(m.p90, sufijo=" %"), f"≤ {UMBRAL_P90:g} %", _cumple(m.p90, UMBRAL_P90)),
        ("Peor \\|sesgo\\| (global y por banda)", _f(peor_sesgo, sufijo=" %"), f"≤ ±{UMBRAL_SESGO:g} %",
         _cumple(peor_sesgo, UMBRAL_SESGO)),
        ("Repetibilidad (CV medio)", _f(m.repetibilidad.media, sufijo=" %"), f"≤ {UMBRAL_CV:g} %",
         _cumple(m.repetibilidad.media, UMBRAL_CV)),
    ]
    for var, etiqueta, umbral in (
        ("distancia", "Invariancia a la distancia", UMBRAL_DISTANCIA),
        ("orientacion", "Vertical vs horizontal", UMBRAL_ORIENTACION),
        ("inclinacion", "Inclinación 0/5/8°", UMBRAL_INCLINACION),
    ):
        d = m.invariancia.get(var, Dispersion())
        filas.append((etiqueta, _f(d.maximo, sufijo=" %"), f"≤ {umbral:g} %", _cumple(d.maximo, umbral)))
    filas.append(("Cobertura", _f(m.cobertura, sufijo=" %"), f"≥ {UMBRAL_COBERTURA:g} %",
                  _cumple(m.cobertura, UMBRAL_COBERTURA, minimo=True)))
    return filas


def informe(capturas: Sequence[Captura], errores: Sequence[str], archivo: str, filas_leidas: int,
            bootstrap: int, semilla: int) -> str:
    lineas = [
        f"# Métricas de precisión contra báscula — `{archivo}`",
        "",
        f"Filas leídas: {filas_leidas} · válidas: {len(capturas)} · con errores (excluidas): "
        f"{filas_leidas - len(capturas) if filas_leidas else 0} · bootstrap: {bootstrap} remuestreos por "
        f"animal, semilla {semilla}.",
        "",
        "`e = (Ŵ − W) / W`. Escenas de rechazo excluidas de las métricas de precisión y de la cobertura.",
    ]
    canales = [c for c in CANALES if any(x.canal == c for x in capturas)]
    for canal in canales:
        m = metricas_canal(capturas, canal, bootstrap, semilla)
        ic = "—" if m.mape_ic is None else f"{m.mape_ic[0]:.1f}–{m.mape_ic[1]:.1f} %"
        lineas += [
            "",
            f"## Canal `{canal}`",
            "",
            f"Capturas válidas: {m.n_validas} · aceptadas: {m.n_aceptadas} · animales: {m.n_animales}",
            "",
            "| Métrica | Valor |",
            "|---|---|",
            f"| MAE | {_f(m.mae, 2, ' kg')} |",
            f"| MAPE (IC 95 %) | {_f(m.mape, sufijo=' %')} ({ic}) |",
            f"| P90 de \\|e\\| | {_f(m.p90, sufijo=' %')} |",
            f"| Sesgo medio | {_f(m.sesgo, sufijo=' %')} |",
            f"| RMSE | {_f(m.rmse, 2, ' kg')} |",
            f"| Bland–Altman (sesgo; límites 95 %) | {_f(m.ba_sesgo, 2, ' kg')}; "
            f"{_f(m.ba_inferior, 2)} a {_f(m.ba_superior, 2, ' kg')} |",
            f"| Cobertura | {_f(m.cobertura, sufijo=' %')} |",
        ]
        if m.bandas:
            lineas += ["", "| Banda (kg) | n | Sesgo | MAPE |", "|---|---|---|---|"]
            lineas += [f"| {b.banda} | {b.n} | {b.sesgo:.1f} % | {b.mape:.1f} % |" for b in m.bandas]
        lineas += ["", "| Dispersión | Media | Máxima | Grupos |", "|---|---|---|---|"]
        r = m.repetibilidad
        lineas.append(f"| Repetibilidad (CV) | {_f(r.media, sufijo=' %')} | {_f(r.maximo, sufijo=' %')} | {r.grupos} |")
        for var, etiqueta in (("distancia", "Distancia"), ("orientacion", "Orientación"), ("inclinacion", "Inclinación")):
            d = m.invariancia.get(var, Dispersion())
            lineas.append(f"| {etiqueta} | {_f(d.media, sufijo=' %')} | {_f(d.maximo, sufijo=' %')} | {d.grupos} |")
        lineas += ["", "Referencia §4.6 (puerta T2; en T0 no se espera cumplir):", "",
                   "| Criterio | Valor | Umbral | Cumple |", "|---|---|---|---|"]
        lineas += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in comparar_umbrales(m)]

    rechazos = rechazo_correcto(capturas)
    lineas += ["", "## Rechazo correcto de escenas inválidas", ""]
    if rechazos:
        lineas += ["| Canal | Escena | n | Rechazadas | % |", "|---|---|---|---|---|"]
        lineas += [f"| {c} | {e} | {n} | {r} | {100 * r / n:.0f} % |" for c, e, n, r in rechazos]
        lineas += ["", "Umbral §4.6: 100 % en `inclinacion_15`, `sin_marcador` y `termico`; ≥95 % en `solape` y `borde`."]
    else:
        lineas.append("Sin escenas de rechazo registradas.")

    if errores:
        lineas += ["", "## Filas excluidas por errores", ""] + [f"- {e}" for e in errores]
    return "\n".join(lineas) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Métricas §4.5 de PLAN_MEJORAS a partir de capturas.csv")
    parser.add_argument("capturas", type=Path, help="CSV con las columnas de plantillas/capturas.csv")
    parser.add_argument("--bootstrap", type=int, default=2000, help="remuestreos para el IC del MAPE")
    parser.add_argument("--semilla", type=int, default=0)
    args = parser.parse_args(argv)

    try:
        filas = leer_csv(args.capturas)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"No se pudo leer {args.capturas}: {exc}", file=sys.stderr)
        return 2
    capturas, errores = validar(filas)
    if not capturas and errores:
        print("\n".join(errores), file=sys.stderr)
        return 2
    sys.stdout.write(informe(capturas, errores, args.capturas.name, len(filas), args.bootstrap, args.semilla))
    if errores:
        excluidas = len({e.split(":", 1)[0] for e in errores})
        print(f"{len(errores)} problema(s) de validación en {excluidas} fila(s) excluida(s) (ver informe).",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
