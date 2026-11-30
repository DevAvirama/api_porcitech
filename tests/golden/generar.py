"""
Regenera las escenas doradas de T3.

    python -m tests.golden.generar --escenas      # vuelve a dibujar los PNG
    python -m tests.golden.generar --esperados    # recalcula esperados.json
    python -m tests.golden.generar --esperados --dry-run   # solo muestra el diff

Regenerar es una decisión revisable: hágalo en un commit propio que explique
qué cambio del pipeline (V1, V5, CV1…) justifica los nuevos valores, y adjunte
la tabla de diferencias que imprime este comando.
"""
import argparse
import json
import platform
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Dict

import cv2
import numpy as np

from tests.golden.escenas import (
    CAMPOS_NUMERICOS,
    DIR_ESCENAS,
    ESCENAS,
    RUTA_ESPERADOS,
    cargar_png,
    ejecutar,
    renderizar,
    resumir,
)


def _commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
    except Exception:
        return "desconocido"


def _metadatos() -> Dict[str, Any]:
    import xgboost

    return {
        "generado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit_base": _commit(),
        "python": platform.python_version(),
        "opencv": cv2.__version__,
        "numpy": np.__version__,
        "xgboost": xgboost.__version__,
    }


def generar_escenas() -> None:
    DIR_ESCENAS.mkdir(parents=True, exist_ok=True)
    for escena in ESCENAS:
        img = renderizar(escena)
        if not cv2.imwrite(str(escena.ruta_png), img, [cv2.IMWRITE_PNG_COMPRESSION, 9]):
            raise RuntimeError(f"No se pudo escribir {escena.ruta_png}")
        print(f"{escena.id}: {escena.ruta_png.name} ({escena.ruta_png.stat().st_size // 1024} KB)")


def calcular_esperados() -> Dict[str, Any]:
    salida: Dict[str, Any] = {}
    for escena in ESCENAS:
        img = cargar_png(escena)
        try:
            salida[escena.id] = {"descripcion": escena.descripcion, "resultado": resumir(ejecutar(escena, img))}
        except ValueError as exc:
            salida[escena.id] = {"descripcion": escena.descripcion, "error": str(exc)}
    return salida


def _diff(anteriores: Dict[str, Any], nuevos: Dict[str, Any]) -> int:
    cambios = 0
    for eid, nuevo in nuevos.items():
        previo = anteriores.get(eid)
        if previo is None:
            print(f"{eid}: NUEVA")
            cambios += 1
            continue
        if "error" in nuevo or "error" in previo:
            if previo.get("error") != nuevo.get("error"):
                print(f"{eid}: error {previo.get('error')!r} -> {nuevo.get('error')!r}")
                cambios += 1
            continue
        for campo, valor in nuevo["resultado"].items():
            antes = previo["resultado"].get(campo)
            if antes == valor:
                continue
            cambios += 1
            if campo in CAMPOS_NUMERICOS and antes and valor is not None:
                print(f"{eid}.{campo}: {antes} -> {valor} ({(valor / antes - 1) * 100:+.2f} %)")
            else:
                print(f"{eid}.{campo}: {antes!r} -> {valor!r}")
    for eid in set(anteriores) - set(nuevos):
        print(f"{eid}: ELIMINADA")
        cambios += 1
    return cambios


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--escenas", action="store_true", help="redibujar los PNG de entrada")
    parser.add_argument("--esperados", action="store_true", help="recalcular esperados.json")
    parser.add_argument("--dry-run", action="store_true", help="mostrar diferencias sin escribir esperados.json")
    args = parser.parse_args(argv)
    if not (args.escenas or args.esperados):
        parser.error("indique --escenas y/o --esperados")

    if args.escenas:
        generar_escenas()
    if args.esperados:
        anteriores = {}
        if RUTA_ESPERADOS.exists():
            anteriores = json.loads(RUTA_ESPERADOS.read_text(encoding="utf-8")).get("escenas", {})
        nuevos = calcular_esperados()
        cambios = _diff(anteriores, nuevos)
        print(f"{cambios} cambio(s) respecto de esperados.json")
        if not args.dry_run:
            documento = {"metadatos": _metadatos(), "escenas": nuevos}
            RUTA_ESPERADOS.write_text(json.dumps(documento, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Escrito {RUTA_ESPERADOS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
