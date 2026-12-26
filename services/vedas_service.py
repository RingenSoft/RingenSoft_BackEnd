"""
Temporadas y vedas vigentes, según las resoluciones publicadas por PRODUCE.

La regla depende de la especie, la fecha, la latitud y la bodega del barco: la misma especie
puede estar cerrada para la flota industrial y tener cuota para la artesanal.

Para actualizar: agrega la norma nueva a NORMAS (gana la primera que coincide) y cambia REVISADO.
Una fecha sin norma registrada devuelve SIN_CONFIRMAR, nunca "abierta".
"""
from datetime import date, datetime, timedelta, timezone

REVISADO = date(2026, 12, 26)
DIAS_CALENDARIO_VIGENTE = 30

ARTESANAL_MAX_M3 = 32.6     # tope de bodega de la flota artesanal y de menor escala
LAT_NORTE_CENTRO = -16.0    # límite entre la zona norte-centro y la zona sur de la anchoveta

CERRADA, CUOTA, EXPLORATORIA, SIN_CONFIRMAR = "CERRADA", "CUOTA", "EXPLORATORIA", "SIN_CONFIRMAR"

_GOB = "https://www.gob.pe/institucion/produce"
_PERUANO = "https://busquedas.elperuano.pe/dispositivo"


def _norma(especie, estado, desde, hasta, norma, url, detalle, *,
           bodega_min=0.0, bodega_max=float("inf"), lat_min=-90.0, lat_max=90.0) -> dict:
    return {
        "especie": especie, "estado": estado, "norma": norma, "url": url, "detalle": detalle,
        "desde": date.fromisoformat(desde), "hasta": date.fromisoformat(hasta) if hasta else None,
        "bodega_min": bodega_min, "bodega_max": bodega_max, "lat_min": lat_min, "lat_max": lat_max,
    }


NORMAS = [
    # --- Anchoveta: artesanal y menor escala ---
    _norma("ANCHOVETA", CUOTA, "2026-08-31", "2026-12-31", "RM 00301-2026-PRODUCE",
           f"{_GOB}/normas-legales/8535715-00301-2026-produce",
           "Solo para consumo humano directo, con una cuota de 75 000 t en todo el litoral.",
           bodega_max=ARTESANAL_MAX_M3),
    # --- Anchoveta: flota industrial ---
    _norma("ANCHOVETA", CERRADA, "2026-08-21", None, "RM 00285-2026-PRODUCE",
           f"{_GOB}/normas-legales/8500453-00285-2026-produce",
           "Temporada norte-centro concluida para la flota industrial. Sigue cerrada hasta que PRODUCE autorice otra.",
           bodega_min=ARTESANAL_MAX_M3, lat_min=LAT_NORTE_CENTRO),
    _norma("ANCHOVETA", CUOTA, "2026-07-01", "2026-12-31", "RM 00185-2026-PRODUCE",
           f"{_PERUANO}/NL/2529622-1",
           "Segunda temporada de la zona sur (desde los 16° S), con una cuota de 251 000 t.",
           bodega_min=ARTESANAL_MAX_M3, lat_max=LAT_NORTE_CENTRO),
    # --- Bonito ---
    _norma("BONITO", CERRADA, "2026-11-01", "2026-11-30", "RM 00386-2026-PRODUCE",
           f"{_GOB}/normas-legales/8772690-00386-2026-produce", "Veda reproductiva en todo el litoral."),
    _norma("BONITO", EXPLORATORIA, "2026-12-01", "2026-12-31", "RM 00449-2026-PRODUCE",
           f"{_GOB}/noticias/1490394",
           "Pesca exploratoria del IMARPE con un tope de 5 000 t. Solo barcos que cumplan sus condiciones.",
           bodega_max=ARTESANAL_MAX_M3),
    # --- Jurel y caballa ---
    *[_norma(especie, CUOTA, "2026-09-01", "2026-12-31", "RM 00302-2026-PRODUCE",
             f"{_PERUANO}/NL/2548967-1", f"Cuota de {cuota} t repartida según bodega y arte de pesca.",
             bodega_max=ARTESANAL_MAX_M3)
      for especie, cuota in (("JUREL", "60 770"), ("CABALLA", "41 333"))],
    # --- Pota ---
    _norma("POTA", CUOTA, "2026-09-24", "2026-12-31", "RM 00339-2026-PRODUCE",
           f"{_PERUANO}/EX/2557625-1", "Cuota de octubre a diciembre para barcos de menos de 10 m³.",
           bodega_max=9.99),
    _norma("POTA", EXPLORATORIA, "2026-12-01", "2026-12-31", "RM 00418-2026-PRODUCE",
           "https://gestion.pe/economia/produce-autoriza-pesca-exploratoria-de-pota-y-bonito-durante-diciembre-ante-el-fen-noticia/",
           "Suspendida para barcos de 10 a 32.6 m³, salvo la pesca exploratoria del IMARPE (máximo dos zarpes).",
           bodega_min=10.0, bodega_max=ARTESANAL_MAX_M3),
    _norma("POTA", CERRADA, "2026-09-24", "2026-11-30", "RM 00339-2026-PRODUCE",
           f"{_PERUANO}/EX/2557625-1", "Suspendida para barcos de 10 a 32.6 m³: cumplieron su cuota del año.",
           bodega_min=10.0, bodega_max=ARTESANAL_MAX_M3),
    # --- Perico ---
    _norma("PERICO", CUOTA, "2026-09-01", "2027-04-30", "RM 00250-2026-PRODUCE",
           "https://actualidadempresarial.pe/normas-legales/resolucion-ministerial-00250-2026-PRODUCE/6357f752-5ffa-4006-8c91-0cefc31c5c12",
           "Temporada 2026-2027 solo para barcos artesanales, con una cuota de 58 000 t.",
           bodega_max=ARTESANAL_MAX_M3),
    _norma("PERICO", CERRADA, "2027-05-01", "2027-09-30", "Veda anual del perico",
           "https://www.infobae.com/peru/2026/08/12/el-perico-desborda-por-el-nino-y-el-gobierno-adelanta-la-temporada-desde-cuando-vuelve-a-mercados-y-cevicherias/",
           "Veda de cada año, del 1 de mayo al 30 de setiembre."),
]

_AVISOS = {
    CUOTA:         "Pesca permitida con cuota. Puede cerrarse antes si la cuota se agota.",
    EXPLORATORIA:  "Solo pesca exploratoria autorizada.",
    CERRADA:       "Pesca cerrada.",
    SIN_CONFIRMAR: "No tenemos una norma confirmada para esta especie, fecha y tamaño de barco. "
                   "Consulta a PRODUCE antes de salir.",
}


def hoy_peru() -> date:
    return datetime.now(timezone(timedelta(hours=-5))).date()


def estado_pesca(especie: str, fecha: date | None = None, lat: float = -9.0, bodega: float = 15.0) -> dict:
    """Situación legal de una especie. La bodega en TM se compara con los m³ de la norma (≈ 1 a 1)."""
    especie = especie.upper()
    fecha = fecha or hoy_peru()
    norma = next((
        n for n in NORMAS
        if n["especie"] == especie
        and n["desde"] <= fecha and (n["hasta"] is None or fecha <= n["hasta"])
        and n["bodega_min"] <= bodega <= n["bodega_max"]
        and n["lat_min"] <= lat <= n["lat_max"]
    ), None)
    estado = norma["estado"] if norma else SIN_CONFIRMAR
    return {
        "especie":    especie,
        "fecha":      fecha.isoformat(),
        "estado":     estado,
        "en_veda":    estado == CERRADA,
        "mensaje":    _AVISOS[estado],
        "detalle":    norma["detalle"] if norma else "",
        "norma":      norma["norma"] if norma else None,
        "url":        norma["url"] if norma else f"{_GOB}/colecciones/1918-vedas",
        "desde":      norma["desde"].isoformat() if norma else None,
        "hasta":      norma["hasta"].isoformat() if norma and norma["hasta"] else None,
        "revisado":   REVISADO.isoformat(),
        "calendario_vencido": (hoy_peru() - REVISADO).days > DIAS_CALENDARIO_VIGENTE,
    }


def zonas_permitidas(puntos: list[dict], especie: str, fecha: date | None, bodega: float) -> list[dict]:
    """Quita los puntos donde la especie está cerrada para ese barco."""
    permitido = {
        lado: not estado_pesca(especie, fecha, lat, bodega)["en_veda"]
        for lado, lat in ((True, LAT_NORTE_CENTRO + 1), (False, LAT_NORTE_CENTRO - 1))
    }
    return [p for p in puntos if permitido[p["lat"] >= LAT_NORTE_CENTRO]]
