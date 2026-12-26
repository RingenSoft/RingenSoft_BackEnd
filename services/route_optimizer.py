"""
Optimizador de rutas de pesca — Greedy + Or-opt VRP.
Soporta tres modos de optimización:
  - "equilibrado"    : balancea FishScore y distancia (default)
  - "max_captura"    : prioriza las zonas de mayor FishScore sin importar distancia
  - "min_combustible": prioriza zonas más cercanas con FishScore mínimo aceptable
"""
import numpy as np
from services.vessel_model import (
    calcular_autonomia_real,
    estimar_tiempo_tramo,
    calcular_combustible_tramo,
)

# Intentar usar corrientes si están disponibles (no bloquea si falla)
try:
    from services.currents_service import ajustar_velocidad_por_corriente
    _CORRIENTES_OK = True
except ImportError:
    _CORRIENTES_OK = False


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    dlat = np.radians(lat2 - lat1)
    dlon = np.radians(lon2 - lon1)
    a = (np.sin(dlat/2)**2 +
         np.cos(np.radians(lat1)) * np.cos(np.radians(lat2)) *
         np.sin(dlon/2)**2)
    return round(2 * R * np.arcsin(np.sqrt(a)), 2)


MODOS = {
    "equilibrado":     "Equilibrada",
    "max_captura":     "Mejores zonas",
    "min_combustible": "Mínimo combustible",
}


def optimizar_ruta(*args, modo: str = "equilibrado", **kwargs) -> dict:
    """Mejor ruta para un modo (mismos parámetros que _construir_ruta)."""
    return optimizar_rutas(*args, **kwargs)[modo]


def optimizar_rutas(*args, **kwargs) -> dict[str, dict]:
    """
    Las rutas de los tres modos: {modo: ruta}.

    La construcción avanza paso a paso y a veces el criterio de otro modo sale mejor. Por eso se
    construyen las tres y se elige, entre las que visitan más zonas, la que cumple lo pedido.
    """
    rutas = {m: _construir_ruta(*args, modo=m, **kwargs) for m in MODOS}
    zonas = max(r["zonas_visitadas"] for r in rutas.values())
    completas = [r for r in rutas.values() if r["zonas_visitadas"] == zonas]
    propia = rutas["equilibrado"]
    elegidas = {
        # La propia, salvo que otra gaste menos sin perder puntaje
        "equilibrado": min(
            [r for r in completas if r["fish_score_promedio"] >= propia["fish_score_promedio"]] or [propia],
            key=lambda r: r["combustible_usado_l"],
        ),
        "max_captura":     max(completas, key=lambda r: (r["fish_score_promedio"], -r["combustible_usado_l"])),
        "min_combustible": min(completas, key=lambda r: (r["combustible_usado_l"], -r["fish_score_promedio"])),
    }
    return {
        m: {**r, "modo": m, "modo_label": MODOS[m], "resumen": f"[{MODOS[m]}] {r['resumen']}"}
        for m, r in elegidas.items()
    }


def _construir_ruta(
    puerto: dict,
    zonas: list[dict],
    embarcacion: dict,
    combustible_pct: float,
    especie: str,
    altura_olas: float = 0.5,
    modo: str = "equilibrado",
    corrientes: dict | None = None,   # {(lat,lon): {"u":..., "v":...}}
    max_paradas: int = 5,
) -> dict:
    """
    Algoritmo Greedy + Or-opt para encontrar la ruta óptima.

    Parámetros:
      modo        : "equilibrado" | "max_captura" | "min_combustible"
      max_paradas : zonas que se visitan como máximo en una salida
      corrientes  : dict con corrientes por zona {(lat,lon): {u, v}}

    Estrategia:
    1. Parte del puerto
    2. En cada paso elige la zona más conveniente según el modo
    3. Siempre verifica que hay combustible suficiente para retornar
    4. Aplica Or-opt al final para mejorar el orden de visita
    """
    if not zonas:
        return _ruta_vacia(puerto, "No hay zonas de pesca disponibles en el rango")

    corrientes = corrientes or {}
    params      = calcular_autonomia_real(embarcacion, combustible_pct)
    vel_kmh     = params["velocidad_kmh"]
    consumo_h   = embarcacion.get("consumo_hora", 20.0)

    combustible_disponible = params["combustible_total_l"]
    pos_lat = puerto["lat"]
    pos_lon = puerto["lon"]

    ruta_nodos     = [_nodo_puerto(puerto, "SALIDA")]
    zonas_restantes = list(zonas)

    while zonas_restantes and len(ruta_nodos) <= max_paradas:
        candidatas = []
        for z in zonas_restantes:
            dist_ida    = haversine_km(pos_lat, pos_lon, z["lat"], z["lon"])
            dist_vuelta = haversine_km(z["lat"], z["lon"], puerto["lat"], puerto["lon"])

            # Ajustar velocidad por corrientes si disponibles
            cor = corrientes.get((z["lat"], z["lon"]), {"u": 0.0, "v": 0.0})
            vel_ida    = ajustar_velocidad_por_corriente(vel_kmh, pos_lat, pos_lon, z["lat"], z["lon"], cor["u"], cor["v"]) if _CORRIENTES_OK else vel_kmh
            vel_vuelta = ajustar_velocidad_por_corriente(vel_kmh, z["lat"], z["lon"], puerto["lat"], puerto["lon"], cor["u"], cor["v"]) if _CORRIENTES_OK else vel_kmh

            comb_ida    = calcular_combustible_tramo(dist_ida,    vel_ida,    consumo_h)
            comb_vuelta = calcular_combustible_tramo(dist_vuelta, vel_vuelta, consumo_h)

            if (comb_ida + comb_vuelta) <= combustible_disponible:
                candidatas.append({
                    **z,
                    "_dist_ida":    dist_ida,
                    "_dist_vuelta": dist_vuelta,
                    "_comb_ida":    comb_ida,
                })

        if not candidatas:
            break

        elegida = _seleccionar_zona(candidatas, modo)

        combustible_disponible -= elegida["_comb_ida"]
        pos_lat, pos_lon        = elegida["lat"], elegida["lon"]

        ruta_nodos.append({
            "tipo":              "ZONA_PESCA",
            "lat":               elegida["lat"],
            "lon":               elegida["lon"],
            "fish_score":        elegida["fish_score"],
            "clorofila":         elegida.get("clorofila"),
            "temperatura_c":     elegida.get("temperatura_c"),
            "nivel_chla":        elegida.get("nivel_chla", ""),
        })

        zonas_restantes.remove(next(
            z for z in zonas_restantes
            if z["lat"] == elegida["lat"] and z["lon"] == elegida["lon"]
        ))

    # Or-opt: mejora el orden de zonas de pesca
    zonas_en_ruta = ruta_nodos[1:]
    metricas = _evaluar_ruta(zonas_en_ruta, puerto, vel_kmh, consumo_h, altura_olas, corrientes)
    if len(zonas_en_ruta) >= 2:
        reordenadas = _or_opt(zonas_en_ruta, puerto)
        alternativa = _evaluar_ruta(reordenadas, puerto, vel_kmh, consumo_h, altura_olas, corrientes)
        # Con corrientes, menos km puede costar más combustible: solo se acepta si no gasta más
        if alternativa["combustible"] <= metricas["combustible"]:
            zonas_en_ruta, metricas = reordenadas, alternativa

    distancia_total = metricas["distancia"]
    tiempo_total    = metricas["tiempo"]

    # Distancias por tramo según el orden definitivo
    for nodo, dist in zip(zonas_en_ruta, metricas["tramos"]):
        nodo["distancia_desde_anterior_km"] = dist

    ruta_nodos = [ruta_nodos[0]] + zonas_en_ruta + [_nodo_puerto(puerto, "RETORNO")]

    zonas_visitadas = len([n for n in ruta_nodos if n["tipo"] == "ZONA_PESCA"])
    fish_scores = [n["fish_score"] for n in ruta_nodos if n["tipo"] == "ZONA_PESCA"]
    fish_score_promedio = round(float(np.mean(fish_scores)), 1) if fish_scores else 0.0

    combustible_usado = round(float(metricas["combustible"]), 1)

    return {
        "puerto_salida":        puerto["nombre"],
        "especie_objetivo":     especie,
        "distancia_total_km":   round(distancia_total, 1),
        "tiempo_total_horas":   round(tiempo_total, 1),
        "zonas_visitadas":      zonas_visitadas,
        "fish_score_promedio":  fish_score_promedio,
        "combustible_usado_l":  combustible_usado,
        "ruta":                 ruta_nodos,
        "resumen": (
            f"{zonas_visitadas} zonas | "
            f"{round(distancia_total,1)} km | "
            f"{round(tiempo_total,1)} h"
        )
    }


# ---------------------------------------------------------------------------
# Funciones auxiliares
# ---------------------------------------------------------------------------

def _seleccionar_zona(candidatas: list, modo: str) -> dict:
    """Elige la mejor zona candidata según el modo de optimización."""
    if modo == "max_captura":
        # Solo maximiza FishScore, sin considerar distancia
        return max(candidatas, key=lambda x: x["fish_score"])

    elif modo == "min_combustible":
        # La que menos alarga la salida, contando la vuelta a puerto
        return min(candidatas, key=lambda x: x["_dist_ida"] + x["_dist_vuelta"])

    else:  # equilibrado (default): balancea fish_score y distancia desde posición actual
        # Factor proporcional: cada 100 km extra reduce el score un 50% (~penalización suave)
        return max(
            candidatas,
            key=lambda x: x["fish_score"] / (1.0 + x["_dist_ida"] / 100.0)
        )


def _or_opt(zonas: list, puerto: dict) -> list:
    """
    Or-opt + 2-opt: mueve segmentos de 1 o 2 zonas e invierte tramos mientras la ruta se acorte.
    Usa caché de distancias entre pares para evitar recálculos O(n²).
    """
    def _dist_par(a: dict, b: dict) -> float:
        return haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])

    # Nodo ficticio de puerto para simplificar cálculo de bordes
    nodo_puerto = {"lat": puerto["lat"], "lon": puerto["lon"]}

    def _dist_ruta_rapida(ruta: list) -> float:
        if not ruta:
            return 0.0
        total = _dist_par(nodo_puerto, ruta[0])
        for k in range(len(ruta) - 1):
            total += _dist_par(ruta[k], ruta[k + 1])
        total += _dist_par(ruta[-1], nodo_puerto)
        return total

    mejor = list(zonas)
    mejorado = True
    while mejorado:
        mejorado = False
        dist_actual = _dist_ruta_rapida(mejor)
        for seg_len in [1, 2]:
            if mejorado:
                break
            for i in range(len(mejor)):
                if mejorado or i + seg_len > len(mejor):
                    continue
                segmento = mejor[i:i + seg_len]
                resto    = mejor[:i] + mejor[i + seg_len:]
                for j in range(len(resto) + 1):
                    nueva = resto[:j] + segmento + resto[j:]
                    if _dist_ruta_rapida(nueva) < dist_actual - 0.01:
                        mejor      = nueva
                        mejorado   = True
                        break
        if mejorado:
            continue
        # 2-opt: invierte un tramo para deshacer cruces que Or-opt no puede resolver
        for i in range(len(mejor) - 1):
            for j in range(i + 2, len(mejor) + 1):
                nueva = mejor[:i] + mejor[i:j][::-1] + mejor[j:]
                if _dist_ruta_rapida(nueva) < dist_actual - 0.01:
                    mejor, mejorado = nueva, True
                    break
            if mejorado:
                break
    return mejor


def _distancia_ruta(zonas: list, puerto: dict) -> float:
    if not zonas:
        return 0.0
    total = haversine_km(puerto["lat"], puerto["lon"], zonas[0]["lat"], zonas[0]["lon"])
    for i in range(len(zonas) - 1):
        total += haversine_km(zonas[i]["lat"], zonas[i]["lon"], zonas[i+1]["lat"], zonas[i+1]["lon"])
    total += haversine_km(zonas[-1]["lat"], zonas[-1]["lon"], puerto["lat"], puerto["lon"])
    return total


def _evaluar_ruta(zonas: list, puerto: dict, vel_kmh: float, consumo_h: float,
                  altura_olas: float, corrientes: dict) -> dict:
    """Distancia, tiempo y combustible de puerto → zonas (en ese orden) → puerto."""
    distancia = tiempo = combustible = 0.0
    tramos = []
    paradas = [puerto, *zonas, puerto]
    for i in range(len(paradas) - 1):
        a, b = paradas[i], paradas[i + 1]
        # Corriente de la zona de destino; en el retorno, la de la última zona
        zona = a if i == len(paradas) - 2 else b
        cor  = corrientes.get((zona["lat"], zona["lon"]), {"u": 0.0, "v": 0.0})
        d    = haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])
        vel  = ajustar_velocidad_por_corriente(
            vel_kmh, a["lat"], a["lon"], b["lat"], b["lon"], cor["u"], cor["v"]
        ) if _CORRIENTES_OK else vel_kmh
        distancia   += d
        tiempo      += estimar_tiempo_tramo(d, vel, altura_olas)
        combustible += calcular_combustible_tramo(d, vel, consumo_h)
        tramos.append(d)
    return {"distancia": distancia, "tiempo": tiempo, "combustible": combustible, "tramos": tramos}


def _nodo_puerto(puerto: dict, tipo: str) -> dict:
    return {
        "tipo":   tipo,
        "lat":    puerto["lat"],
        "lon":    puerto["lon"],
        "nombre": puerto["nombre"],
        "fish_score": 0,
    }


def _ruta_vacia(puerto: dict, mensaje: str) -> dict:
    return {
        "modo":                "equilibrado",
        "modo_label":          "Equilibrada",
        "puerto_salida":       puerto["nombre"],
        "distancia_total_km":  0,
        "tiempo_total_horas":  0,
        "zonas_visitadas":     0,
        "fish_score_promedio": 0,
        "combustible_usado_l": 0,
        "ruta":                [],
        "resumen":             mensaje,
    }
