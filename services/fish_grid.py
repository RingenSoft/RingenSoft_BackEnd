import numpy as np
from shapely.geometry import LineString, Point, Polygon
from shapely.prepared import prep
from services.costa import COSTA_PERU

# Resolución de la grilla: 0.2 grados ~ 22 km entre puntos
RESOLUCION_GRADOS = 0.2

# Franja evaluada, medida desde la costa real. Las primeras 5 millas náuticas quedan fuera:
# son zona de reproducción y pesca artesanal de menor escala.
COSTA_MIN_KM = 9.3
COSTA_MAX_KM = 370.0    # 200 millas náuticas

KM_POR_GRADO = 111.32
LAT_NORTE, LAT_SUR = -3.39, -18.35    # límites marítimos con Ecuador y Chile

_costa  = LineString([(lon, lat) for lat, lon in COSTA_PERU])
_tierra = Polygon([*_costa.coords, (-60.0, _costa.coords[-1][1]), (-60.0, _costa.coords[0][1])]).buffer(0)
# Encogida ~4 km porque el trazo 1:50 m no es exacto
_tierra_segura = _tierra.buffer(-0.04)
_tierra_prep   = prep(_tierra_segura)

# Puertos pesqueros del Perú con coordenadas GPS reales (norte a sur)
PUERTOS_PERU = [
    {"id": "TUMBES",        "nombre": "Tumbes",           "lat": -3.57,  "lon": -80.45},
    {"id": "TALARA",        "nombre": "Talara",           "lat": -4.57,  "lon": -81.27},
    {"id": "PAITA",         "nombre": "Paita",            "lat": -5.09,  "lon": -81.11},
    {"id": "SECHURA",       "nombre": "Sechura",          "lat": -5.56,  "lon": -80.82},
    {"id": "CHICAMA",       "nombre": "Puerto Chicama",   "lat": -7.70,  "lon": -79.45},
    {"id": "SALAVERRY",     "nombre": "Salaverry",        "lat": -8.22,  "lon": -78.98},
    {"id": "CHIMBOTE",      "nombre": "Chimbote",         "lat": -9.07,  "lon": -78.59},
    {"id": "COISHCO",       "nombre": "Coishco",          "lat": -9.01,  "lon": -78.58},
    {"id": "CASMA",         "nombre": "Casma",            "lat": -9.47,  "lon": -78.32},
    {"id": "HUARMEY",       "nombre": "Huarmey",          "lat": -10.07, "lon": -78.15},
    {"id": "SUPE",          "nombre": "Supe",             "lat": -10.79, "lon": -77.78},
    {"id": "HUACHO",        "nombre": "Huacho",           "lat": -11.11, "lon": -77.61},
    {"id": "CHANCAY",       "nombre": "Chancay",          "lat": -11.57, "lon": -77.27},
    {"id": "CALLAO",        "nombre": "Callao",           "lat": -12.05, "lon": -77.15},
    {"id": "PUCUSANA",      "nombre": "Pucusana",         "lat": -12.47, "lon": -76.80},
    {"id": "PISCO",         "nombre": "Pisco",            "lat": -13.71, "lon": -76.22},
    {"id": "TAMBO_DE_MORA", "nombre": "Tambo de Mora",   "lat": -13.47, "lon": -76.19},
    {"id": "ATICO",         "nombre": "Atico",            "lat": -16.23, "lon": -73.68},
    {"id": "QUILCA",        "nombre": "Quilca",           "lat": -16.72, "lon": -72.42},
    {"id": "CAMANA",         "nombre": "Camaná",           "lat": -16.62, "lon": -72.71},
    {"id": "MOLLENDO",      "nombre": "Mollendo",         "lat": -17.02, "lon": -72.01},
    {"id": "MATARANI",      "nombre": "Matarani",         "lat": -17.00, "lon": -72.11},
    {"id": "ILO",           "nombre": "Ilo",              "lat": -17.64, "lon": -71.34},
]

# Cache en memoria para no recalcular la grilla en cada request
_grilla_cache = None

def generar_grilla() -> list[dict]:
    """
    Genera puntos en el mar peruano con resolución de ~22 km, entre 5 y 200 millas de la costa.
    Cachea el resultado en memoria.
    """
    global _grilla_cache
    if _grilla_cache is not None:
        return _grilla_cache

    puntos = []
    for lat in np.arange(-18.3, LAT_NORTE, RESOLUCION_GRADOS):
        for lon in np.arange(-85.0, -70.0, RESOLUCION_GRADOS):
            punto = Point(lon, lat)
            if _tierra.contains(punto):
                continue
            if COSTA_MIN_KM <= _costa.distance(punto) * KM_POR_GRADO <= COSTA_MAX_KM:
                puntos.append({
                    "lat": round(float(lat), 4),
                    "lon": round(float(lon), 4),
                    "fish_score": 0.0,
                    "temperatura_c": None,
                    "clorofila": None,
                    "score_temp": 0.0,
                    "score_chla": 0.0,
                    "score_clima": 0.0,
                })

    _grilla_cache = puntos
    return puntos


def filtrar_por_radio(
    puntos: list[dict],
    lat_origen: float,
    lon_origen: float,
    radio_km: float
) -> list[dict]:
    """
    Filtra puntos dentro de un radio en km desde el puerto de origen.
    Usa fórmula de Haversine para distancia precisa.
    """
    R = 6371.0
    resultado = []
    for p in puntos:
        dlat = np.radians(p["lat"] - lat_origen)
        dlon = np.radians(p["lon"] - lon_origen)
        a = (np.sin(dlat / 2) ** 2 +
             np.cos(np.radians(lat_origen)) *
             np.cos(np.radians(p["lat"])) *
             np.sin(dlon / 2) ** 2)
        distancia_km = 2 * R * np.arcsin(np.sqrt(a))
        if distancia_km <= radio_km:
            resultado.append({**p, "distancia_km": round(distancia_km, 1)})
    return resultado


def calcular_radio_km(
    velocidad_nudos: float,
    autonomia_horas: float,
    combustible_actual_pct: float = 1.0
) -> float:
    """
    Calcula el radio máximo de operación en km.
    Reserva siempre el 40% del combustible para el retorno seguro.
    """
    velocidad_kmh = velocidad_nudos * 1.852
    horas_disponibles = autonomia_horas * combustible_actual_pct
    horas_ida = horas_disponibles * 0.60  # 60% para ir, 40% para volver
    radio = velocidad_kmh * horas_ida
    return round(radio, 1)


def get_puerto(id_puerto: str) -> dict | None:
    """Retorna datos del puerto por ID."""
    id_puerto = id_puerto.upper().replace("CAMANÃ", "CAMANA")   # id antiguo mal codificado
    for p in PUERTOS_PERU:
        if p["id"] == id_puerto:
            return p
    return None


def cruza_tierra(a: dict, b: dict) -> bool:
    """True si el tramo recto entre dos puntos pasa por tierra firme."""
    return _tierra_prep.intersects(LineString([(a["lon"], a["lat"]), (b["lon"], b["lat"])]))


def zonas_alcanzables(puerto: dict, radio_km: float) -> list[dict]:
    """Puntos de la grilla dentro del radio y con navegación directa desde el puerto."""
    puntos = filtrar_por_radio(generar_grilla(), puerto["lat"], puerto["lon"], radio_km)
    # Algunos puertos quedan unos km tierra adentro del trazo: no se cuenta el entorno del puerto
    origen = Point(puerto["lon"], puerto["lat"])
    tierra = prep(_tierra_segura.difference(origen.buffer(0.2)))
    return [
        p for p in puntos
        if not tierra.intersects(LineString([(puerto["lon"], puerto["lat"]), (p["lon"], p["lat"])]))
    ]
