"""
Aviso diario por WhatsApp: a qué hora habrá buen mar mañana en el puerto habitual.
Solo se envía a quien lo activó en su perfil y si Twilio está configurado.
"""
import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import or_, select, update

from database import AsyncSessionLocal
from models import Usuario
from services.fish_grid import get_puerto
from services.weather_service import obtener_pronostico_48h
from services.whatsapp_service import enviar_alerta_whatsapp, whatsapp_disponible

logger = logging.getLogger(__name__)

PERU = timezone(timedelta(hours=-5))
HORA_ENVIO, HORA_LIMITE = 18, 21   # entre 6 y 9 p. m., para decidir la salida del día siguiente
MIN_HORAS_VENTANA = 3


def _hora(h: int) -> str:
    h %= 24
    return f"{h % 12 or 12} {'a. m.' if h < 12 else 'p. m.'}"


def mejor_ventana(horas: list[dict]) -> tuple[int, int] | None:
    """Tramo seguido más largo en verde, como (inicio, fin) dentro de la lista."""
    mejor, inicio = None, None
    for i, h in enumerate([*horas, {"nivel": None}]):
        if h["nivel"] == "VERDE":
            inicio = i if inicio is None else inicio
        elif inicio is not None:
            if mejor is None or i - inicio > mejor[1] - mejor[0]:
                mejor = (inicio, i)
            inicio = None
    return mejor if mejor and mejor[1] - mejor[0] >= MIN_HORAS_VENTANA else None


def redactar(nombre_puerto: str, dia: date, horas: list[dict]) -> str | None:
    """Texto del aviso, o None si no hay pronóstico completo para ese día."""
    del_dia = [h for h in horas if h["hora"].startswith(dia.isoformat())]
    if len(del_dia) < 24 or any(h["nivel"] == "SIN_DATOS" for h in del_dia):
        return None
    cuando = f"Mañana {dia:%d/%m} en {nombre_puerto}"
    ventana = mejor_ventana(del_dia)
    if ventana is None:
        peor = "mar peligroso, no salgas" if any(h["nivel"] == "ROJO" for h in del_dia) else "mar movido, sal con precaución"
        olas = max(h["olas_m"] for h in del_dia)
        viento = max(h["viento_kmh"] for h in del_dia)
        return f"{cuando}: {peor}. Olas hasta {olas:.1f} m y viento hasta {viento:.0f} km/h."
    a, b = ventana
    tramo = del_dia[a:b]
    rango = "todo el día" if b - a == 24 else f"de {_hora(a)} a {_hora(b)}"
    return (f"{cuando}: buen mar {rango.rstrip('.')}. Olas hasta {max(h['olas_m'] for h in tramo):.1f} m "
            f"y viento hasta {max(h['viento_kmh'] for h in tramo):.0f} km/h.")


async def aviso_de_manana(id_puerto: str) -> str | None:
    puerto = get_puerto(id_puerto)
    if not puerto:
        return None
    manana = datetime.now(PERU).date() + timedelta(days=1)
    pronostico = await obtener_pronostico_48h(puerto["lat"], puerto["lon"])
    return redactar(puerto["nombre"], manana, pronostico["horas"])


async def enviar_avisos_pendientes() -> int:
    """Envía el aviso a quien aún no lo recibió hoy. Devuelve cuántos salieron."""
    hoy, enviados = datetime.now(PERU).date(), 0
    pendiente = or_(Usuario.ultimo_aviso.is_(None), Usuario.ultimo_aviso < hoy)
    async with AsyncSessionLocal() as db:
        filas = (await db.execute(
            select(Usuario.id_usuario, Usuario.telefono, Usuario.zona_habitual).where(
                Usuario.avisos_whatsapp.is_(True), Usuario.telefono.isnot(None),
                Usuario.telefono != "", Usuario.zona_habitual.isnot(None), pendiente,
            )
        )).all()
        for id_usuario, telefono, zona in filas:
            texto = await aviso_de_manana(zona)
            if not texto:
                continue
            # Se reserva antes de enviar: con varios procesos, solo uno consigue la fila
            reserva = await db.execute(
                update(Usuario).where(Usuario.id_usuario == id_usuario, pendiente).values(ultimo_aviso=hoy)
            )
            await db.commit()
            if not reserva.rowcount:
                continue
            if await asyncio.to_thread(enviar_alerta_whatsapp, telefono, texto):
                enviados += 1
            else:   # se libera para reintentar en la siguiente vuelta
                await db.execute(update(Usuario).where(Usuario.id_usuario == id_usuario).values(ultimo_aviso=None))
                await db.commit()
    return enviados


async def bucle_avisos() -> None:
    while whatsapp_disponible():
        if HORA_ENVIO <= datetime.now(PERU).hour < HORA_LIMITE:
            try:
                enviados = await enviar_avisos_pendientes()
                if enviados:
                    logger.info("Avisos de mar enviados: %d", enviados)
            except Exception:
                logger.exception("Error al enviar los avisos de mar")
        await asyncio.sleep(600)
