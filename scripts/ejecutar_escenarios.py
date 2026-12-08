"""Ejecuta los escenarios de evaluación.

Uso: python scripts/ejecutar_escenarios.py [--etiqueta baseline] [--solo nombre_escenario]
La fuente externa (normativa del Minsal) se enciende con AGENTE_NORMATIVA=1 y suma el escenario consulta_normativa.
Deja logs/trazas.jsonl y logs/resultados.jsonl, que lee el dashboard.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sabores.evaluacion import ESCENARIOS, ESCENARIOS_EXTERNA, ejecutar_corrida  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--etiqueta", default="baseline", help="nombre de la corrida (baseline, optimizado...)")
ap.add_argument("--solo", help="ejecutar un solo escenario por nombre")
args = ap.parse_args()
todos = ESCENARIOS + (ESCENARIOS_EXTERNA if os.getenv("AGENTE_NORMATIVA", "0").lower() in ("1", "true") else [])
esc = [e for e in todos if not args.solo or e.nombre == args.solo]
if not esc:
    sys.exit(f"Escenario desconocido. Opciones: {[e.nombre for e in todos]}")
ejecutar_corrida(args.etiqueta, esc)
