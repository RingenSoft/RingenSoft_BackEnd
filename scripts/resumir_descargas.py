"""
Resume las descargas de anchoveta de PRODUCE (dataset/, 9 MB) en datos/descargas_anchoveta_2024.json,
que es lo único que necesita la API.   Uso: python scripts/resumir_descargas.py
"""
import csv
import json
import statistics
from collections import defaultdict
from pathlib import Path

RAIZ = Path(__file__).parent.parent
ORIGEN = RAIZ / "dataset" / "DS7_DescargasAnchoveta_234Trim2024.csv"
DESTINO = RAIZ / "datos" / "descargas_anchoveta_2024.json"

# Puerto del archivo → puerto de la app (el mismo o el más cercano)
PUERTOS = {
    "CHIMBOTE": "CHIMBOTE", "SAMANCO": "CHIMBOTE", "COISHCO": "COISHCO", "MALABRIGO": "CHICAMA",
    "CALLAO": "CALLAO", "CARQUIN": "HUACHO", "VEGUETA": "HUACHO", "SUPE": "SUPE",
    "TAMBO DE MORA": "TAMBO_DE_MORA", "BAYOVAR": "SECHURA", "CHANCAY": "CHANCAY",
    "PARACAS (PISCO)": "PISCO", "PACOCHA": "ILO", "ILO": "ILO", "MATARANI": "MATARANI",
    "MOLLENDO": "MOLLENDO",
}


def resumir() -> dict:
    grupos: dict[tuple, list[float]] = defaultdict(list)
    with ORIGEN.open(encoding="latin-1", newline="") as f:
        for fila in csv.DictReader(f, delimiter=";"):
            tm = float(fila["TMDESCARGADA"])
            casco = "ACERO" if fila["CASCO"].startswith("ACERO") else "MADERA"
            zona = "SUR" if fila["ZONA"] == "Sur" else "NORTE_CENTRO"
            for lugar in (PUERTOS[fila["PUERTO"]], zona):
                grupos[lugar, casco].append(tm)
                grupos[lugar, "TODOS"].append(tm)
    resumen: dict[str, dict] = defaultdict(dict)
    for (lugar, casco), valores in sorted(grupos.items()):
        if len(valores) < 30:
            continue   # muy pocas para dar un rango
        p25, p50, p75 = statistics.quantiles(valores, n=4)
        resumen[lugar][casco] = {"n": len(valores), "p25": round(p25, 1), "p50": round(p50, 1), "p75": round(p75, 1)}
    return resumen


if __name__ == "__main__":
    DESTINO.write_text(json.dumps(resumir(), indent=1), encoding="utf-8")
    print(DESTINO, DESTINO.stat().st_size, "bytes")
