import asyncio
import logging
import time
import httpx
import numpy as np

logger = logging.getLogger(__name__)

ERDDAP_BASE = "https://coastwatch.pfeg.noaa.gov/erddap/griddap"
# Otros servidores de la NOAA, para cuando el principal falla. OceanWatch está al día en
# temperatura, pero su clorofila lleva semanas de atraso: para esa se usa CoastWatch.
ERDDAP_OCEANWATCH = "https://oceanwatch.pifsc.noaa.gov/erddap/griddap"   # longitudes 0-360
ERDDAP_COASTWATCH = "https://coastwatch.noaa.gov/erddap/griddap"

# Mar peruano con margen: se descarga completo en una sola petición por variable
LAT_MIN, LAT_MAX = -18.5, -3.0
LON_MIN, LON_MAX = -82.5, -70.0

TTL_MAPA_S      = 3 * 3600   # los satélites publican como máximo una vez al día
REINTENTO_S     = 5 * 60     # espera tras un fallo de ERDDAP, para no saturarlo
TTL_RESPALDO_S  = 15 * 60    # con datos de respaldo, se vuelve a probar el principal cada 15 min

TEMP_OPTIMA = {
    "ANCHOVETA": {"min": 14.0, "max": 20.0, "ideal": 17.0},
    "BONITO":    {"min": 18.0, "max": 24.0, "ideal": 21.0},
    "CABALLA":   {"min": 15.0, "max": 22.0, "ideal": 18.5},
    "JUREL":     {"min": 14.0, "max": 21.0, "ideal": 17.5},
    # IMARPE 2015: la flota potera pescó sobre todo entre 18.4 y 22 °C
    "POTA":      {"min": 18.4, "max": 22.0, "ideal": 20.2},
    # Pacífico oriental: hábitat 21.5-27.5 °C, y casi el 80 % de las capturas entre 25 y 28 °C
    "PERICO":    {"min": 21.5, "max": 28.0, "ideal": 26.0},
}
ESPECIES_VALIDAS = frozenset(TEMP_OPTIMA)
MARGEN_TEMP_C = 4.0   # grados fuera del rango en los que el puntaje cae de 50 a 0


class _MapaSatelital:
    """
    Mapa regional de una variable (resolución ~0.1°) guardado en memoria.
    Evita hacer varias peticiones a ERDDAP por cada punto de la grilla.
    """

    def __init__(self, nombre: str, consultas: list[str], fuente: str,
                 respaldo: list[str], fuente_respaldo: str, base_respaldo: str = ERDDAP_COASTWATCH):
        self.nombre    = nombre
        self.consultas = consultas   # la primera manda; las demás rellenan huecos (nubes)
        self.fuente    = fuente
        self.respaldo  = respaldo    # solo se piden si falla alguna principal
        self.fuente_respaldo = fuente_respaldo
        self.base_respaldo   = base_respaldo
        self._capas: list[tuple] = []
        self._vence    = 0.0
        self._lock     = asyncio.Lock()

    async def _descargar(self, client: httpx.AsyncClient, consulta: str, base: str, fuente: str) -> tuple:
        giro = 360 if base == ERDDAP_OCEANWATCH else 0
        region = f"[({LAT_MIN}):{{paso}}:({LAT_MAX})][({LON_MIN + giro}):{{paso}}:({LON_MAX + giro})]"
        dataset, tiempo, paso = consulta.split("|")
        resp = await client.get(f"{base}/{dataset}{tiempo}{region.format(paso=paso)}")
        resp.raise_for_status()
        return *await asyncio.to_thread(self._parsear, resp), fuente

    async def _descargar_varias(self, client, consultas: list[str], base: str, fuente: str) -> list[tuple]:
        res = await asyncio.gather(
            *[self._descargar(client, c, base, fuente) for c in consultas], return_exceptions=True
        )
        for error in (r for r in res if isinstance(r, BaseException)):
            logger.warning("%s de %s no disponible: %r", self.nombre, fuente, error)
        return [r for r in res if not isinstance(r, BaseException) and len(r[1])]

    @staticmethod
    def _parsear(resp: httpx.Response) -> tuple:
        filas = resp.json()["table"]["rows"]
        # Columnas: time, [altitude], latitude, longitude, valor
        datos = np.array(
            [(f[-3], f[-2], f[-1]) for f in filas if f[-1] is not None], dtype=np.float32
        ).reshape(-1, 3)
        if len(datos) and datos[:, 2].min() > 200:   # temperatura en kelvin
            datos[:, 2] -= 273.15
        datos[datos[:, 1] > 180, 1] -= 360
        return filas[0][0][:10], datos

    async def cargar(self) -> None:
        if time.monotonic() < self._vence:
            return
        async with self._lock:   # si llegan varias peticiones, solo una descarga
            if time.monotonic() < self._vence:
                return
            async with httpx.AsyncClient(timeout=25.0) as client:
                capas = await self._descargar_varias(client, self.consultas, ERDDAP_BASE, self.fuente)
            completo = len(capas) == len(self.consultas)
            if not completo:   # con menos espera: ya hay alguien aguardando
                async with httpx.AsyncClient(timeout=12.0) as client:
                    capas += await self._descargar_varias(
                        client, self.respaldo, self.base_respaldo, self.fuente_respaldo
                    )
            if capas:
                self._capas = capas
            # Si todo falló se conserva el mapa anterior (con su fecha real) y se reintenta pronto
            self._vence = time.monotonic() + (
                TTL_MAPA_S if completo else TTL_RESPALDO_S if capas else REINTENTO_S
            )

    async def valor(self, lat: float, lon: float, delta: float) -> tuple[float, str, str] | None:
        """Promedio alrededor del punto, fecha y fuente del dato, o None si no hay dato."""
        await self.cargar()
        for fecha, datos, fuente in self._capas:
            cerca = (np.abs(datos[:, 0] - lat) <= delta) & (np.abs(datos[:, 1] - lon) <= delta)
            if cerca.any():
                return float(datos[cerca, 2].mean()), fecha, fuente
        return None


_mapa_sst = _MapaSatelital(
    "SST", ["jplMURSST41.json?analysed_sst|[(last)]|10"], "NASA MUR SST / ERDDAP",
    ["CRW_sst_v3_1.json?analysed_sst|[(last)]|2"], "NOAA CoralTemp / OceanWatch", ERDDAP_OCEANWATCH,
)
# Respaldo: pasadas diarias de Copernicus Sentinel-3; varios días para rellenar las nubes
_mapa_chla = _MapaSatelital("clorofila", [
    "erdMBchla8day_LonPM180.json?chlorophyll|[(last)][(0)]|4",
    "erdMBchla8day_LonPM180.json?chlorophyll|[last-8][(0)]|4",
], "MODIS Aqua / ERDDAP NOAA", [
    f"noaacwS3{sat}OLCIchlaDaily.json?chlor_a|[last{dia}][(0)]|3"
    for dia in ("", "-1", "-2", "-3") for sat in "AB"
], "Copernicus Sentinel-3 / NOAA CoastWatch")


async def precargar_mapas() -> None:
    """Descarga los mapas al arrancar para que la primera consulta ya sea rápida."""
    await asyncio.gather(_mapa_sst.cargar(), _mapa_chla.cargar())


async def obtener_temperatura_mar(lat: float, lon: float) -> dict:
    dato = await _mapa_sst.valor(lat, lon, delta=0.11)
    if dato is None:
        return {"temperatura_c": None, "fuente": "jplMURSST41", "disponible": False}
    return {
        "temperatura_c": round(dato[0], 2),
        "fuente": dato[2],
        "disponible": True,
        "fecha_dato": dato[1],
    }


async def obtener_clorofila(lat: float, lon: float) -> dict:
    dato = await _mapa_chla.valor(lat, lon, delta=0.21)
    if dato is None:
        return {
            "clorofila_mg_m3": None,
            "nivel": "SIN_DATOS",
            "disponible": False,
            "error": "No se encontraron datos recientes de clorofila"
        }
    chla = round(dato[0], 3)
    nivel, descripcion = _clasificar_clorofila(chla)
    return {
        "clorofila_mg_m3": chla,
        "nivel": nivel,
        "descripcion": descripcion,
        "fuente": dato[2],
        "disponible": True,
        "fecha_dato": dato[1],
    }


def _clasificar_clorofila(chla: float) -> tuple:
    if chla >= 5.0:
        return ("MUY_ALTA", "Zona muy productiva — alta probabilidad de cardúmenes")
    elif chla >= 2.0:
        return ("ALTA", "Zona productiva — buena probabilidad de pesca")
    elif chla >= 0.5:
        return ("MEDIA", "Zona con actividad moderada")
    else:
        return ("BAJA", "Zona poco productiva")


def calcular_score_temperatura(temp_c: float, especie: str) -> float:
    """
    Retorna 0-100 según qué tan cercana está la temperatura al óptimo de la especie.
    """
    if temp_c is None:
        return 50.0  # valor neutro si no hay dato

    rango = TEMP_OPTIMA.get(especie.upper(), TEMP_OPTIMA["ANCHOVETA"])

    # 100 en el ideal, 50 en los bordes del rango y baja poco a poco hasta 0 fuera de él:
    # así dos especies fuera de su rango no puntúan igual si una está mucho más lejos
    borde = rango["min"] if temp_c < rango["ideal"] else rango["max"]
    fuera = max(rango["min"] - temp_c, temp_c - rango["max"])
    if fuera > 0:
        score = 50.0 * (1 - fuera / MARGEN_TEMP_C)
    else:
        score = 100.0 - 50.0 * abs(temp_c - rango["ideal"]) / abs(borde - rango["ideal"])
    return round(max(0.0, score), 1)


def calcular_score_clorofila(chla: float) -> float:
    """
    Retorna 0-100 según concentración de clorofila-a.
    Escala logarítmica ajustada para la Corriente de Humboldt:
      0.1 mg/m³ →  ~9   (oligotrófico)
      0.5 mg/m³ →  ~24  (bajo)
      1.0 mg/m³ →  ~33  (moderado)
      5.0 mg/m³ →  ~56  (productivo)
     10.0 mg/m³ →  ~67  (muy productivo)
     20.0 mg/m³ →  ~77  (zona de surgencia)
     50.0 mg/m³ →  ~91  (surgencia intensa)
    """
    if chla is None or chla <= 0:
        return 0.0
    import math
    score = min(100.0, 35.0 * math.log10(1 + chla * 8))
    return round(score, 1)


async def obtener_datos_zona(lat: float, lon: float, especie: str = "ANCHOVETA") -> dict:
    """
    Función principal: retorna todos los datos oceanográficos de un punto
    más los scores calculados para el algoritmo FishScore.
    """
    sst, chla = await asyncio.gather(
        obtener_temperatura_mar(lat, lon),
        obtener_clorofila(lat, lon),
    )

    score_temp = calcular_score_temperatura(sst.get("temperatura_c"), especie)
    score_chla = calcular_score_clorofila(chla.get("clorofila_mg_m3"))

    return {
        "latitud": lat,
        "longitud": lon,
        "especie": especie,
        "temperatura": sst,
        "clorofila": chla,
        "scores": {
            "temperatura": score_temp,
            "clorofila": score_chla,
        }
    }