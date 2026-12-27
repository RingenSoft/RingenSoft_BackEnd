import asyncio
import logging
import os
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Query, Depends, Request, Response, UploadFile, File, Form, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, AfterValidator, Field, StringConstraints, field_validator
from typing import Annotated, List, Literal, Optional
from slowapi import Limiter
from slowapi.util import get_remote_address
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, select, or_, update, func as sqlfunc
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert
from database import AsyncSessionLocal, get_db
import auth

logger = logging.getLogger(__name__)
from models import (
    Usuario, Embarcacion, HistorialRuta, Avistamiento, BitacoraCapturas, FotoAvistamiento, PlanViaje, Mantenimiento,
    MensajeComunidad, SolicitudContacto, VotoAvistamiento,
)
from services.weather_service import obtener_condiciones_mar
from services.captura_service import estimar_captura
from services.ocean_service import ESPECIES_VALIDAS, obtener_datos_zona
from services.fish_grid import (
    calcular_radio_km, get_puerto, zonas_alcanzables, PUERTOS_PERU
)
from services.fish_score import calcular_scores_zona, pesos_de, seleccionar_mejores_zonas, _score_clima
from services.route_optimizer import haversine_km, optimizar_ruta, optimizar_rutas
from services.currents_service import obtener_corrientes
from services.vedas_service import estado_pesca, zonas_permitidas

router = APIRouter(prefix="/api/v2", tags=["v2"])


def _ip_cliente(request: Request) -> str:
    """
    IP real para los límites de peticiones. En Render todas llegan desde su proxy: sin esto
    el límite sería compartido entre todos los usuarios. Cloudflare siempre reescribe esta
    cabecera, pero fuera de Render cualquiera podría inventarla.
    """
    ip = request.headers.get("cf-connecting-ip") if os.getenv("RENDER") else None
    return ip or get_remote_address(request)


limiter = Limiter(key_func=_ip_cliente)

MAX_IMG_BYTES = 2 * 1024 * 1024  # la app reduce la foto antes de enviarla


# --- WebSocket manager (chat en tiempo real) ---
class _ChatManager:
    def __init__(self):
        self._conns: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self._conns.append(ws)

    def disconnect(self, ws: WebSocket):
        if ws in self._conns:
            self._conns.remove(ws)

    async def broadcast(self, payload: dict):
        for ws in list(self._conns):
            try:
                await ws.send_json(payload)
            except Exception:
                self.disconnect(ws)

chat_manager = _ChatManager()


# --- AUTH ---
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
oauth2_scheme = HTTPBearer()

async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db)
):
    token = credentials.credentials
    payload = auth.decodificar_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Token inválido o expirado")
    username = payload.get("sub")
    result = await db.execute(select(Usuario).where(Usuario.username == username))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Usuario no encontrado")
    return user


async def get_usuario_opcional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(HTTPBearer(auto_error=False)),
    db: AsyncSession = Depends(get_db),
) -> Optional[Usuario]:
    """Usuario autenticado, o None si la petición no trae token."""
    return await get_current_user(credentials, db) if credentials else None


def _rol(usuario: Usuario) -> str:
    """ADMIN para los usuarios de la variable ADMIN_USUARIOS (separados por comas)."""
    admins = {u.strip() for u in os.getenv("ADMIN_USUARIOS", "").split(",") if u.strip()}
    return "ADMIN" if usuario.username in admins else usuario.rol


async def solo_admin(usuario: Usuario = Depends(get_current_user)) -> Usuario:
    if _rol(usuario) != "ADMIN":
        raise HTTPException(status_code=403, detail="Solo para administradores")
    return usuario


async def cuenta_real(usuario: Usuario = Depends(get_current_user)) -> Usuario:
    """La comunidad es pública: las cuentas de demostración la ven, pero no escriben en ella."""
    if usuario.rol == "DEMO":
        raise HTTPException(status_code=403, detail="En la demostración no se publica en la comunidad. Crea tu cuenta para participar.")
    return usuario


# --- PROPIEDAD DE DATOS ---
def _rutas_de(usuario: Usuario):
    """Condición SQL: rutas calculadas por el usuario o hechas con sus embarcaciones."""
    return or_(
        HistorialRuta.id_usuario == usuario.id_usuario,
        HistorialRuta.id_embarcacion.in_(
            select(Embarcacion.id_embarcacion).where(Embarcacion.owner_id == usuario.id_usuario)
        ),
    )


async def _validar_embarcacion_propia(
    db: AsyncSession, id_embarcacion: Optional[str], usuario: Optional[Usuario]
) -> None:
    """404 si se indica una embarcación que no es del usuario."""
    if not id_embarcacion:
        return
    barco = await db.get(Embarcacion, id_embarcacion)
    if not barco or not usuario or barco.owner_id != usuario.id_usuario:
        raise HTTPException(status_code=404, detail="Embarcación no encontrada")


def _mensaje_bloqueo(clima: dict) -> str:
    if clima.get("datos_disponibles", True):
        return "No es seguro salir al mar con las condiciones actuales."
    return "No hay datos de clima en este momento: no se puede confirmar que sea seguro salir. Intenta de nuevo en unos minutos."


def _tipo_imagen(contenido: bytes) -> Optional[str]:
    """Tipo según los primeros bytes del archivo; None si no es una imagen permitida."""
    if contenido.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if contenido.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if contenido.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if contenido[:4] == b"RIFF" and contenido[8:12] == b"WEBP":
        return "image/webp"
    return None


# --- SCHEMAS ---
ZONA_PERU = timezone(timedelta(hours=-5))
MAX_ZONAS_EVALUADAS = 200
ZONAS_CANDIDATAS = 40    # mejores zonas entre las que elige cada modo de ruta
MAX_PARADAS = 10


def _texto(maximo: int, minimo: int = 0):
    """Texto sin espacios sobrantes y del largo que admite su columna."""
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=minimo, max_length=maximo)]


# Límites de una embarcación: los mismos al guardarla y al calcular su ruta
Bodega     = Annotated[float, Field(ge=0.5, le=500)]
Velocidad  = Annotated[float, Field(ge=1, le=40)]
Consumo    = Annotated[float, Field(ge=1, le=500)]
Autonomia  = Annotated[float, Field(ge=2, le=240)]
Tripulacion = Annotated[int, Field(ge=1, le=100)]
Anio       = Annotated[int, Field(ge=1950, le=2100)]
IdFila     = Annotated[int, Field(ge=1, le=2**31 - 1)]
MENSAJE_SIN_ZONAS = (
    "No hay zonas de pesca alcanzables: con esta autonomía y combustible la embarcación no llega "
    "a la zona permitida (desde 5 millas de la costa) y vuelve."
)


class RutaRequest(BaseModel):
    id_puerto:        str
    especie:          str = "ANCHOVETA"
    combustible_pct:  float = Field(1.0, allow_inf_nan=False)   # 0.0 a 1.0 (100% = tanque lleno)
    velocidad_nudos:  Optional[float] = None
    autonomia_horas:  Optional[float] = None
    consumo_hora:     Optional[float] = None
    capacidad_bodega: Optional[float] = None
    anio_fabricacion: Optional[int]   = None
    tripulacion:      Optional[int]   = None
    top_zonas:        int = 5
    id_embarcacion:   Optional[str]   = None   # saved to history when provided
    fecha:            Optional[date]  = None   # día de salida; hoy si no se indica


def _perfil_embarcacion(req: RutaRequest) -> dict:
    """Datos del barco para el cálculo, con valores por defecto; 422 si no son posibles."""
    velocidad_nudos  = req.velocidad_nudos   or 10.0
    consumo_hora     = req.consumo_hora       or 20.0
    autonomia_horas  = req.autonomia_horas    or 24.0
    capacidad_bodega = req.capacidad_bodega   or 15.0
    anio_fabricacion = req.anio_fabricacion   or 2015

    errores_emb = []
    if not (1.0 <= velocidad_nudos <= 40.0):
        errores_emb.append(f"velocidad_nudos debe estar entre 1 y 40 (recibido: {velocidad_nudos})")
    if not (1.0 <= consumo_hora <= 500.0):
        errores_emb.append(f"consumo_hora debe estar entre 1 y 500 L/h (recibido: {consumo_hora})")
    if not (2.0 <= autonomia_horas <= 240.0):
        errores_emb.append(f"autonomia_horas debe estar entre 2 y 240 h (recibido: {autonomia_horas})")
    if not (0.5 <= capacidad_bodega <= 500.0):
        errores_emb.append(f"capacidad_bodega debe estar entre 0.5 y 500 TM (recibido: {capacidad_bodega})")
    if not (1950 <= anio_fabricacion <= datetime.now().year):
        errores_emb.append(f"anio_fabricacion debe estar entre 1950 y {datetime.now().year}")
    if errores_emb:
        raise HTTPException(status_code=422, detail={"errores_embarcacion": errores_emb})

    return {
        "velocidad_promedio": velocidad_nudos,
        "consumo_hora":       consumo_hora,
        "autonomia_horas":    autonomia_horas,
        "capacidad_bodega":   capacidad_bodega,
        "anio_fabricacion":   anio_fabricacion,
        "tripulacion_max":    req.tripulacion or 6,
    }


# --- ENDPOINTS ---

def _validar_especie(especie: str) -> str:
    especie = especie.upper()
    if especie not in ESPECIES_VALIDAS:
        raise HTTPException(status_code=400, detail=f"Especie inválida. Válidas: {sorted(ESPECIES_VALIDAS)}")
    return especie


def _respuesta_veda(temporada: dict, **extra) -> dict:
    return {
        "status": "VEDA",
        "mensaje": f"{temporada['especie'].capitalize()}: pesca cerrada para este barco y esta zona. {temporada['detalle']}",
        "temporada": temporada,
        **extra,
    }


def _score_sin_distancia(ocean: dict, clima: dict) -> float:
    """FishScore de un punto sin puerto de origen: se reescala (falta el 20 % de distancia) a 0-100."""
    p = pesos_de(ocean["especie"])
    parcial = (
        ocean["scores"]["clorofila"]   * p["clorofila"] +
        ocean["scores"]["temperatura"] * p["temperatura"] +
        _score_clima(clima)            * p["clima"]
    )
    return round(parcial / (1 - p["distancia"]), 1)


@router.get("/condiciones")
async def get_condiciones(
    lat:     float = Query(..., examples=[-9.07]),
    lon:     float = Query(..., examples=[-78.59]),
    especie: str   = Query("ANCHOVETA")
):
    """Condiciones actuales de una zona: clima, temperatura, clorofila y FishScore."""
    especie = _validar_especie(especie)
    try:
        clima, ocean = await asyncio.gather(
            obtener_condiciones_mar(lat, lon),
            obtener_datos_zona(lat, lon, especie),
        )
        fish_score_preliminar = _score_sin_distancia(ocean, clima)
        return {
            "zona": {"latitud": lat, "longitud": lon, "especie": especie},
            "clima": clima,
            "oceanografia": ocean,
            "fish_score_preliminar": fish_score_preliminar,
        }
    except Exception as e:
        logger.exception("Error en /condiciones lat=%s lon=%s", lat, lon)
        raise HTTPException(status_code=500, detail="Error al obtener condiciones de la zona")


@router.get("/puertos")
async def get_puertos():
    """Lista de puertos pesqueros disponibles."""
    return {"puertos": PUERTOS_PERU}


@router.get("/pronostico")
async def get_pronostico(
    lat: float = Query(..., examples=[-9.07]),
    lon: float = Query(..., examples=[-78.59]),
):
    """Pronóstico horario de olas y viento para las próximas 48h + mejor ventana para salir."""
    from services.weather_service import obtener_pronostico_48h
    try:
        return await obtener_pronostico_48h(lat, lon)
    except Exception as e:
        logger.exception("Error en /pronostico lat=%s lon=%s", lat, lon)
        raise HTTPException(status_code=500, detail="Error al obtener pronóstico")


@router.post("/ruta-optima")
@limiter.limit("10/minute")
async def post_ruta_optima(
    request: Request,
    req: RutaRequest,
    usuario: Optional[Usuario] = Depends(get_usuario_opcional),
    db: AsyncSession = Depends(get_db),
):
    """
    Calcula la ruta óptima de pesca para una embarcación.
    Usa datos reales de satélite (NASA/NOAA) y algoritmo VRP + 2-opt.
    """
    # 1. Validar puerto
    puerto = get_puerto(req.id_puerto)
    if not puerto:
        ids_validos = [p["id"] for p in PUERTOS_PERU]
        raise HTTPException(
            status_code=404,
            detail=f"Puerto '{req.id_puerto}' no encontrado. Válidos: {ids_validos}"
        )

    # 2. Validar especie
    especie = _validar_especie(req.especie)

    # 3. Construir y validar perfil de embarcación
    embarcacion = _perfil_embarcacion(req)
    capacidad_bodega = embarcacion["capacidad_bodega"]

    combustible_pct = max(0.1, min(1.0, req.combustible_pct))
    await _validar_embarcacion_propia(db, req.id_embarcacion, usuario)
    await db.commit()   # libera la conexión: el cálculo espera varios segundos a otros servicios

    try:
        # 4. Obtener clima en el puerto de salida
        clima = await obtener_condiciones_mar(puerto["lat"], puerto["lon"])

        # 5. Bloquear si condiciones peligrosas
        if not clima["navegacion_segura"]:
            return {
                "status": "BLOQUEADO",
                "alerta": clima["alerta"],
                "mensaje": _mensaje_bloqueo(clima),
                "ruta": None
            }

        # 6. Generar grilla y filtrar por radio
        radio_km = calcular_radio_km(
            embarcacion["velocidad_promedio"],
            embarcacion["autonomia_horas"],
            combustible_pct
        )
        puntos_alcanzables = zonas_alcanzables(puerto, radio_km)

        if not puntos_alcanzables:
            return {
                "status": "SIN_ZONAS",
                "mensaje": MENSAJE_SIN_ZONAS,
                "radio_km": radio_km,
                "resultado": None,
            }

        # 7. Quitar las zonas donde la especie está cerrada para este barco
        temporada = estado_pesca(especie, req.fecha, puerto["lat"], capacidad_bodega)
        puntos_alcanzables = zonas_permitidas(puntos_alcanzables, especie, req.fecha, capacidad_bodega)
        if not puntos_alcanzables:
            return _respuesta_veda(temporada, resultado=None)

        # FishScores de las zonas más cercanas
        puntos_alcanzables.sort(key=lambda p: p.get("distancia_km", 999))
        muestra = puntos_alcanzables[:MAX_ZONAS_EVALUADAS]

        scored = await calcular_scores_zona(muestra, especie, puerto["lat"], puerto["lon"])

        # 8. Seleccionar mejores zonas (más zonas = el optimizador tiene más para elegir)
        mejores = seleccionar_mejores_zonas(
            scored, top_n=ZONAS_CANDIDATAS, score_minimo=20.0
        )

        if not mejores:
            mejores = scored[:5]

        # 9. Optimizar ruta
        altura_olas = clima["mar"]["altura_olas_m"]
        resultado = optimizar_ruta(
            puerto=puerto,
            zonas=mejores,
            embarcacion=embarcacion,
            combustible_pct=combustible_pct,
            especie=especie,
            altura_olas=altura_olas,
            corrientes=await obtener_corrientes([(z["lat"], z["lon"]) for z in mejores]),
            max_paradas=max(1, min(req.top_zonas, MAX_PARADAS)),
        )
        zonas_nodos = [n for n in resultado["ruta"] if n["tipo"] == "ZONA_PESCA"]
        clorofila_vals = [n["clorofila"] for n in zonas_nodos if n.get("clorofila") is not None]
        clorofila_media = round(sum(clorofila_vals) / len(clorofila_vals), 4) if clorofila_vals else None
        temp_mar = scored[0].get("temperatura_c") if scored else None
        captura = await estimar_captura(db, usuario, especie, puerto, capacidad_bodega, req.id_embarcacion, {
            "fish_score": resultado["fish_score_promedio"], "clorofila": clorofila_media,
            "temperatura": temp_mar, "olas": altura_olas, "viento": clima["viento"]["velocidad_kmh"],
            "distancia": resultado["distancia_total_km"], "zonas": resultado["zonas_visitadas"],
        })
        resultado["captura"] = captura
        resultado["carga_estimada_tm"] = captura["tm"]

        # 10. Guardar en historial si hubo zonas visitadas
        if resultado.get("zonas_visitadas", 0) > 0:
            nueva_ruta = HistorialRuta(
                id_embarcacion      = req.id_embarcacion,
                id_usuario          = usuario.id_usuario if usuario else None,
                distancia_total_km  = resultado["distancia_total_km"],
                combustible_usado   = resultado["combustible_usado_l"],
                carga_estimada_tm   = resultado["carga_estimada_tm"],
                condicion_olas_m    = altura_olas,
                condicion_viento    = clima["viento"]["velocidad_kmh"],
                temp_mar_c          = temp_mar,
                especie_objetivo    = especie,
                fish_score_promedio = resultado.get("fish_score_promedio"),
                zonas_visitadas_num = resultado.get("zonas_visitadas"),
                tiempo_total_horas  = resultado.get("tiempo_total_horas"),
                clorofila_promedio  = clorofila_media,
                ruta_json           = resultado.get("ruta"),
            )
            db.add(nueva_ruta)
            await db.commit()

        return {
            "status": "OK",
            "alerta": clima["alerta"],
            "radio_operacion_km": radio_km,
            "puntos_evaluados": len(muestra),
            "temporada": temporada,
            "resultado": resultado,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error en /ruta-optima puerto=%s especie=%s", req.id_puerto, req.especie)
        raise HTTPException(status_code=500, detail="Error al calcular la ruta óptima")


@router.post("/rutas-comparadas")
@limiter.limit("5/minute")
async def post_rutas_comparadas(
    request: Request,
    req: RutaRequest,
    usuario: Optional[Usuario] = Depends(get_usuario_opcional),
    db: AsyncSession = Depends(get_db),
):
    """
    Calcula 3 rutas alternativas (equilibrada, mejores zonas, mínimo combustible)
    para que el capitán elija la que mejor se ajuste a sus objetivos.
    """
    puerto = get_puerto(req.id_puerto)
    if not puerto:
        raise HTTPException(status_code=404, detail=f"Puerto '{req.id_puerto}' no encontrado.")

    especie = _validar_especie(req.especie)

    embarcacion = _perfil_embarcacion(req)
    combustible_pct = max(0.1, min(1.0, req.combustible_pct))
    await db.commit()   # libera la conexión durante el cálculo

    try:
        clima = await obtener_condiciones_mar(puerto["lat"], puerto["lon"])
        if not clima["navegacion_segura"]:
            return {"status": "BLOQUEADO", "alerta": clima["alerta"], "mensaje": _mensaje_bloqueo(clima), "rutas": None}

        radio_km = calcular_radio_km(
            embarcacion["velocidad_promedio"],
            embarcacion["autonomia_horas"],
            combustible_pct,
        )
        puntos   = zonas_alcanzables(puerto, radio_km)
        if not puntos:
            return {"status": "SIN_ZONAS", "alerta": clima["alerta"], "mensaje": MENSAJE_SIN_ZONAS, "rutas": []}
        temporada = estado_pesca(especie, req.fecha, puerto["lat"], embarcacion["capacidad_bodega"])
        puntos = zonas_permitidas(puntos, especie, req.fecha, embarcacion["capacidad_bodega"])
        if not puntos:
            return _respuesta_veda(temporada, rutas=[])
        puntos.sort(key=lambda p: p.get("distancia_km", 999))
        muestra  = puntos[:MAX_ZONAS_EVALUADAS]
        scored   = await calcular_scores_zona(muestra, especie, puerto["lat"], puerto["lon"])
        mejores  = seleccionar_mejores_zonas(scored, top_n=ZONAS_CANDIDATAS, score_minimo=10.0) or scored[:5]

        altura_olas = clima["mar"]["altura_olas_m"]

        corrientes = await obtener_corrientes([(z["lat"], z["lon"]) for z in mejores])

        # La captura esperada es de la salida completa: no cambia con el modo de ruta
        captura = await estimar_captura(
            db, usuario, especie, puerto, embarcacion["capacidad_bodega"], req.id_embarcacion
        )
        por_modo = optimizar_rutas(
            puerto=puerto,
            zonas=mejores,
            embarcacion=embarcacion,
            combustible_pct=combustible_pct,
            especie=especie,
            altura_olas=altura_olas,
            corrientes=corrientes,
            max_paradas=max(1, min(req.top_zonas, MAX_PARADAS)),
        )
        rutas = [
            {**r, "captura": captura, "carga_estimada_tm": captura["tm"]} for r in por_modo.values()
        ]

        return {
            "status":            "OK",
            "alerta":            clima["alerta"],
            "radio_operacion_km": radio_km,
            "puntos_evaluados":  len(muestra),
            "temporada":         temporada,
            "rutas":             rutas,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error en /rutas-comparadas puerto=%s especie=%s", req.id_puerto, req.especie)
        raise HTTPException(status_code=500, detail="Error al calcular rutas comparadas")


# --- ENDPOINTS ML ---

@router.post("/ml/entrenar")
async def ml_entrenar(
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Entrena o re-entrena el modelo ML con los datos históricos disponibles. Requiere autenticación."""
    try:
        from services.ml_service import entrenar_modelo
        resultado = await entrenar_modelo(db)
        return resultado
    except Exception as e:
        logger.exception("Error al entrenar modelo ML")
        raise HTTPException(status_code=500, detail="Error al entrenar el modelo")


@router.get("/ml/estado")
async def ml_estado():
    """Retorna el estado actual del modelo ML (samples, R², fecha de entrenamiento)."""
    try:
        from services.ml_service import estado_modelo
        return estado_modelo()
    except Exception as e:
        logger.exception("Error al consultar estado ML")
        raise HTTPException(status_code=500, detail="Error al consultar estado del modelo")


def _telefono_valido(v: Optional[str]) -> Optional[str]:
    # Vacío = borrar el número. Un contacto mal escrito haría fallar el SOS.
    if v and not re.fullmatch(r"\+?(?:[\s-]?\d){9,15}", v):
        raise ValueError("El teléfono debe tener entre 9 y 15 dígitos, con código de país")
    return v

Telefono = Annotated[Optional[_texto(20)], AfterValidator(_telefono_valido)]


class LoginRequest(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=200)

class RegistroRequest(BaseModel):
    username:        _texto(50, 3)
    password:        str = Field(min_length=6, max_length=200)
    nombre_completo: _texto(100, 1)
    telefono:        Telefono = None


@router.post("/auth/login")
@limiter.limit("10/minute")
async def login(request: Request, req: LoginRequest, db: AsyncSession = Depends(get_db)):
    # El teclado del celular suele añadir un espacio al final del usuario
    user = await db.scalar(
        select(Usuario).where(Usuario.username.in_({req.username, req.username.strip()}))
        .order_by((Usuario.username == req.username).desc()).limit(1)
    )
    # bcrypt es lento a propósito: en otro hilo no detiene a los demás usuarios
    if not user or not await asyncio.to_thread(auth.verificar_password, req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Credenciales incorrectas")

    token = auth.crear_access_token({"sub": user.username})
    return {
        "access_token":  token,
        "token_type":    "bearer",
        "nombre":        user.nombre_completo,
        "rol":           _rol(user),
        "id_usuario":    user.id_usuario,
        "zona_habitual": user.zona_habitual,
    }


@router.post("/auth/registro")
@limiter.limit("5/minute")
async def registro(request: Request, req: RegistroRequest, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Usuario).where(Usuario.username == req.username))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="El usuario ya existe")

    nuevo = Usuario(
        username        = req.username,
        password_hash   = await asyncio.to_thread(auth.encriptar_password, req.password),
        nombre_completo = req.nombre_completo,
        rol             = "PESCADOR",
        telefono        = req.telefono or None,
    )
    db.add(nuevo)
    try:
        await db.commit()
    except IntegrityError:   # otro registro con el mismo nombre en el mismo instante
        raise HTTPException(status_code=400, detail="El usuario ya existe")

    token = auth.crear_access_token({"sub": nuevo.username})
    return {
        "access_token": token,
        "token_type":   "bearer",
        "nombre":       nuevo.nombre_completo,
        "id_usuario":   nuevo.id_usuario,
    }


# --- HISTORIAL ---
@router.get("/historial")
async def get_historial(
    id_embarcacion: Optional[str] = Query(None),
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Retorna el historial de rutas. Acepta ?id_embarcacion=X para filtrar."""
    query = select(HistorialRuta).where(_rutas_de(current_user)).order_by(HistorialRuta.fecha_calculo.desc())
    if id_embarcacion:
        query = query.where(HistorialRuta.id_embarcacion == id_embarcacion)
    result = await db.execute(query.limit(50))
    rutas = result.scalars().all()
    return {
        "usuario": current_user.nombre_completo,
        "total":   len(rutas),
        "rutas": [
            {
                "id":             r.id_ruta,
                "fecha":          r.fecha_calculo.isoformat() if r.fecha_calculo else None,
                "distancia_km":   r.distancia_total_km,
                "carga_estimada": r.carga_estimada_tm,
                "captura_real":   r.captura_real_tm,
                "especie":        r.especie_objetivo,
                "condicion_olas": r.condicion_olas_m,
                "temp_mar":       r.temp_mar_c,
                "id_embarcacion": r.id_embarcacion,
                "fish_score":     r.fish_score_promedio,
                "tiempo_horas":   r.tiempo_total_horas,
            }
            for r in rutas
        ]
    }


@router.get("/historial/pendientes")
async def get_historial_pendientes(
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Rutas calculadas que aún no tienen captura real reportada."""
    result = await db.execute(
        select(HistorialRuta)
        .where(_rutas_de(current_user))
        .where(HistorialRuta.captura_real_tm.is_(None))
        .where(HistorialRuta.distancia_total_km.isnot(None))
        .order_by(HistorialRuta.fecha_calculo.desc())
        .limit(20)
    )
    rutas = result.scalars().all()
    return {
        "total": len(rutas),
        "rutas": [
            {
                "id":             r.id_ruta,
                "fecha":          r.fecha_calculo.isoformat() if r.fecha_calculo else None,
                "especie":        r.especie_objetivo or "—",
                "distancia_km":   r.distancia_total_km,
                "carga_estimada": r.carga_estimada_tm,
                "id_embarcacion": r.id_embarcacion or "—",
                "fish_score":     r.fish_score_promedio,
                "tiempo_horas":   r.tiempo_total_horas,
            }
            for r in rutas
        ]
    }

# --- EMBARCACIONES ---
class EmbarcacionCreate(BaseModel):
    nombre:            _texto(100, 1)
    capacidad_bodega:  Bodega
    velocidad_promedio: Velocidad = 10.0
    consumo_hora:      Consumo = 20.0
    autonomia_horas:   Autonomia = 24.0
    tipo_motor:        _texto(50) = "DIESEL"
    material_casco:    _texto(50) = "FIBRA"
    tripulacion_max:   Tripulacion = 6
    anio_fabricacion:  Anio = 2015

@router.get("/embarcaciones")
async def get_embarcaciones(
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(Embarcacion).where(Embarcacion.owner_id == current_user.id_usuario)
    )
    barcos = result.scalars().all()
    return [
        {
            "id_embarcacion":    b.id_embarcacion,
            "nombre":            b.nombre,
            "capacidad_bodega":  b.capacidad_bodega,
            "velocidad_promedio": b.velocidad_promedio,
            "consumo_hora":      b.consumo_hora,
            "autonomia_horas":   b.autonomia_horas,
            "material_casco":    b.material_casco,
            "tripulacion_max":   b.tripulacion_max,
            "anio_fabricacion":  b.anio_fabricacion,
            "estado":            b.estado,
            "puerto_base_id":    b.puerto_base_id,
        }
        for b in barcos
    ]

@router.post("/embarcaciones")
async def crear_embarcacion(
    req: EmbarcacionCreate,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    import uuid
    id_nuevo = f"E-{current_user.id_usuario}-{str(uuid.uuid4())[:6].upper()}"
    barco = Embarcacion(
        id_embarcacion    = id_nuevo,
        nombre            = req.nombre,
        capacidad_bodega  = req.capacidad_bodega,
        velocidad_promedio= req.velocidad_promedio,
        consumo_hora      = req.consumo_hora,
        autonomia_horas   = req.autonomia_horas,
        tipo_motor        = req.tipo_motor,
        material_casco    = req.material_casco,
        tripulacion_max   = req.tripulacion_max,
        anio_fabricacion  = req.anio_fabricacion,
        owner_id          = current_user.id_usuario,
    )
    db.add(barco)
    await db.commit()
    return {"id_embarcacion": barco.id_embarcacion, "nombre": barco.nombre}

class EmbarcacionUpdate(BaseModel):
    nombre:             Optional[_texto(100, 1)] = None
    capacidad_bodega:   Optional[Bodega]      = None
    velocidad_promedio: Optional[Velocidad]   = None
    consumo_hora:       Optional[Consumo]     = None
    autonomia_horas:    Optional[Autonomia]   = None
    tipo_motor:         Optional[_texto(50)]  = None
    material_casco:     Optional[_texto(50)]  = None
    tripulacion_max:    Optional[Tripulacion] = None
    anio_fabricacion:   Optional[Anio]        = None

@router.patch("/embarcaciones/{id_embarcacion}")
async def actualizar_embarcacion(
    id_embarcacion: str,
    req: EmbarcacionUpdate,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Updates editable fields of a vessel. Only the owner can update."""
    result = await db.execute(
        select(Embarcacion).where(
            Embarcacion.id_embarcacion == id_embarcacion,
            Embarcacion.owner_id == current_user.id_usuario
        )
    )
    barco = result.scalar_one_or_none()
    if not barco:
        raise HTTPException(status_code=404, detail="Embarcación no encontrada")

    for field, value in req.model_dump(exclude_none=True).items():
        setattr(barco, field, value)

    await db.commit()
    return {"mensaje": "Embarcación actualizada", "id_embarcacion": barco.id_embarcacion}


@router.delete("/embarcaciones/{id_embarcacion}")
async def eliminar_embarcacion(
    id_embarcacion: str,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Elimina una embarcación propia y sus mantenimientos. Sus rutas y capturas se conservan."""
    result = await db.execute(
        select(Embarcacion).where(
            Embarcacion.id_embarcacion == id_embarcacion,
            Embarcacion.owner_id == current_user.id_usuario
        )
    )
    barco = result.scalar_one_or_none()
    if not barco:
        raise HTTPException(status_code=404, detail="Embarcación no encontrada")

    await db.execute(
        update(HistorialRuta).where(HistorialRuta.id_embarcacion == id_embarcacion)
        .values(id_embarcacion=None, id_usuario=current_user.id_usuario)
    )
    for modelo in (BitacoraCapturas, PlanViaje):
        await db.execute(update(modelo).where(modelo.id_embarcacion == id_embarcacion).values(id_embarcacion=None))
    await db.execute(delete(Mantenimiento).where(Mantenimiento.id_embarcacion == id_embarcacion))
    await db.delete(barco)
    await db.commit()
    return {"mensaje": "Embarcación eliminada", "id_embarcacion": id_embarcacion}


@router.get("/zonas-calor")
async def get_zonas_calor(
    puerto_id: str = "CHIMBOTE",
    especie: str = "ANCHOVETA",
    bodega: float = Query(15.0, gt=0, description="TM de bodega: la temporada depende del tamaño del barco"),
):
    """Retorna FishScores de todas las zonas alcanzables para el mapa de calor."""

    especie = _validar_especie(especie)

    puerto = get_puerto(puerto_id)
    if not puerto:
        raise HTTPException(status_code=404, detail="Puerto no encontrado")

    try:
        puntos = zonas_alcanzables(puerto, 300)
        scored = await calcular_scores_zona(puntos, especie, puerto["lat"], puerto["lon"])
        return {
            "puerto": puerto,
            "especie": especie,
            "temporada": estado_pesca(especie, None, puerto["lat"], bodega),
            "zonas": [
                {
                    "lat":        z["lat"],
                    "lon":        z["lon"],
                    "fish_score": z["fish_score"],
                    "clorofila":  z.get("clorofila"),
                    "temperatura": z.get("temperatura_c"),
                    "nivel_chla": z.get("nivel_chla", ""),
                }
                for z in scored
            ]
        }
    except Exception as e:
        logger.exception("Error en /zonas-calor puerto=%s", puerto_id)
        # Retornar zonas vacías con advertencia en vez de HTTP 500
        return {
            "puerto": puerto,
            "especie": especie,
            "zonas": [],
            "advertencia": "No se pudieron calcular las zonas. Intenta de nuevo en unos minutos."
        }
@router.get("/estadisticas")
async def get_estadisticas(
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Estadísticas agregadas de las rutas del usuario autenticado."""
    propias = _rutas_de(current_user)
    # Una sola consulta por especie; los totales salen de sumar sus filas
    filas = (await db.execute(
        select(
            HistorialRuta.especie_objetivo,
            sqlfunc.count(HistorialRuta.id_ruta).label("rutas"),
            sqlfunc.count(HistorialRuta.captura_real_tm).label("con_captura"),
            sqlfunc.coalesce(sqlfunc.sum(HistorialRuta.distancia_total_km), 0).label("km"),
            sqlfunc.coalesce(sqlfunc.sum(HistorialRuta.captura_real_tm), 0).label("captura"),
        ).where(propias).group_by(HistorialRuta.especie_objetivo)
    )).all()
    if not filas:
        return {"total": 0, "por_especie": [], "top_rutas": [], "capturas_reales": 0}

    por_especie = [
        {
            "especie":     f.especie_objetivo or "DESCONOCIDA",
            "rutas":       f.rutas,
            "km_total":    round(float(f.km), 1),
            "captura_total": round(float(f.captura), 2),
        }
        for f in filas
    ]

    # Top 5 por distancia y últimas 20 — limitadas
    top_result = await db.execute(
        select(HistorialRuta)
        .where(propias, HistorialRuta.distancia_total_km.isnot(None))
        .order_by(HistorialRuta.distancia_total_km.desc())
        .limit(5)
    )
    top_rutas = top_result.scalars().all()

    ultimas_result = await db.execute(
        select(HistorialRuta).where(propias).order_by(HistorialRuta.fecha_calculo.desc()).limit(20)
    )
    ultimas = ultimas_result.scalars().all()

    def _ruta_dict(r, include_fish=False):
        d = {
            "id":           r.id_ruta,
            "especie":      r.especie_objetivo,
            "distancia":    r.distancia_total_km,
            "carga":        r.carga_estimada_tm,
            "captura_real": r.captura_real_tm,
            "fecha":        r.fecha_calculo.isoformat() if r.fecha_calculo else None,
            "olas":         r.condicion_olas_m,
            "temp_mar":     r.temp_mar_c,
        }
        if include_fish:
            d["fish_score"]   = r.fish_score_promedio
            d["tiempo_horas"] = r.tiempo_total_horas
        return d

    return {
        "total":          sum(f.rutas for f in filas),
        "km_total":       round(float(sum(f.km for f in filas)), 1),
        "captura_total_tm": round(float(sum(f.captura for f in filas)), 2),
        "capturas_reales": sum(f.con_captura for f in filas),
        "por_especie":    por_especie,
        "top_rutas":      [_ruta_dict(r) for r in top_rutas],
        "ultimas_rutas":  [_ruta_dict(r, include_fish=True) for r in ultimas],
    }


class EstadoUpdate(BaseModel):
    estado: Literal["EN_PUERTO", "EN_MAR", "MANTENIMIENTO"]

@router.patch("/embarcaciones/{id_embarcacion}/estado")
async def cambiar_estado_embarcacion(
    id_embarcacion: str,
    req: EstadoUpdate,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Updates vessel status (EN_PUERTO / EN_MAR / MANTENIMIENTO)."""
    result = await db.execute(
        select(Embarcacion).where(
            Embarcacion.id_embarcacion == id_embarcacion,
            Embarcacion.owner_id == current_user.id_usuario
        )
    )
    barco = result.scalar_one_or_none()
    if not barco:
        raise HTTPException(status_code=404, detail="Embarcación no encontrada")
    barco.estado = req.estado
    await db.commit()
    return {"id_embarcacion": barco.id_embarcacion, "estado": barco.estado}


class AvistamientoCreate(BaseModel):
    especie:     str
    zona:        _texto(100, 1)
    descripcion: _texto(500, 1)


def _avistamiento_a_dict(a: Avistamiento) -> dict:
    return {
        "id":          a.id,
        "especie":     a.especie,
        "zona":        a.zona,
        "descripcion": a.descripcion,
        "fecha":       a.fecha.isoformat() if a.fecha else None,
        "votos":       a.votos,
        "foto_url":    a.foto_url,
        "id_usuario":  a.id_usuario,
    }

@router.get("/avistamientos")
async def get_avistamientos(db: AsyncSession = Depends(get_db)):
    """Lista los últimos 50 avistamientos reportados por la comunidad."""
    result = await db.execute(
        select(Avistamiento).order_by(Avistamiento.fecha.desc()).limit(50)
    )
    return [_avistamiento_a_dict(a) for a in result.scalars().all()]

@router.post("/avistamientos")
async def crear_avistamiento(
    req: AvistamientoCreate,
    current_user: Usuario = Depends(cuenta_real),
    db: AsyncSession = Depends(get_db)
):
    """Publica un nuevo avistamiento de cardumen."""
    nuevo = Avistamiento(
        especie     = _validar_especie(req.especie),
        zona        = req.zona,
        descripcion = req.descripcion,
        id_usuario  = current_user.id_usuario,
    )
    db.add(nuevo)
    await db.commit()
    return _avistamiento_a_dict(nuevo)


@router.delete("/avistamientos/{id_avistamiento}")
async def eliminar_avistamiento(
    id_avistamiento: int,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Elimina un avistamiento propio, con su foto y sus votos."""
    borrado = await db.execute(delete(Avistamiento).where(
        Avistamiento.id == id_avistamiento, Avistamiento.id_usuario == current_user.id_usuario
    ))
    if not borrado.rowcount:
        raise HTTPException(status_code=404, detail="Avistamiento no encontrado")
    await db.commit()
    return {"mensaje": "Avistamiento eliminado", "id": id_avistamiento}


@router.get("/avistamientos/{id_avistamiento}/foto")
async def get_foto_avistamiento(id_avistamiento: int, db: AsyncSession = Depends(get_db)):
    foto = await db.get(FotoAvistamiento, id_avistamiento)
    if not foto:
        raise HTTPException(status_code=404, detail="Foto no encontrada")
    return Response(foto.contenido, media_type=foto.tipo, headers={
        "Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
    })

@router.patch("/avistamientos/{id_avistamiento}/votar")
@limiter.limit("10/minute")
async def votar_avistamiento(
    request: Request,
    id_avistamiento: int,
    current_user: Usuario = Depends(cuenta_real),
    db: AsyncSession = Depends(get_db)
):
    """Incrementa el contador de votos de un avistamiento. Requiere autenticación."""
    result = await db.execute(
        select(Avistamiento).where(Avistamiento.id == id_avistamiento)
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Avistamiento no encontrado")
    if item.id_usuario == current_user.id_usuario:
        raise HTTPException(status_code=400, detail="No puedes votar tu propio avistamiento")
    voto = await db.execute(
        insert(VotoAvistamiento)
        .values(id_avistamiento=id_avistamiento, id_usuario=current_user.id_usuario)
        .on_conflict_do_nothing()
    )
    if voto.rowcount == 0:
        raise HTTPException(status_code=400, detail="Ya marcaste este avistamiento como útil")
    item.votos = Avistamiento.votos + 1   # lo suma la base: dos votos a la vez cuentan los dos
    await db.flush()
    await db.refresh(item, ["votos"])
    await db.commit()
    return {"id": item.id, "votos": item.votos}


# --- PLANES DE VIAJE ---
class PlanCreate(BaseModel):
    nombre_viaje:    _texto(200, 1)
    puerto_id:       str
    especie:         str
    fecha_salida:    str
    hora_salida:     str = Field("06:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    id_embarcacion:  Optional[str] = None
    combustible_pct: float = Field(0.9, ge=0, le=1)
    notas:           Optional[_texto(500)] = None
    condiciones_json: Optional[str] = Field(None, max_length=2000)

    @field_validator("fecha_salida")
    @classmethod
    def _fecha_no_pasada(cls, v: str) -> str:
        try:
            fecha = date.fromisoformat(v)
        except ValueError:
            raise ValueError("La fecha de salida no es válida")
        if fecha < datetime.now(ZONA_PERU).date():
            raise ValueError("La fecha de salida ya pasó")
        return v

class PlanEstadoUpdate(BaseModel):
    estado: Literal["PLANIFICADO", "COMPLETADO", "CANCELADO"]

def _plan_to_dict(p: PlanViaje) -> dict:
    return {
        "id":             p.id,
        "nombre_viaje":   p.nombre_viaje,
        "puerto_id":      p.puerto_id,
        "especie":        p.especie,
        "fecha_salida":   p.fecha_salida,
        "hora_salida":    p.hora_salida,
        "id_embarcacion": p.id_embarcacion,
        "combustible_pct": p.combustible_pct,
        "notas":          p.notas,
        "estado":         p.estado,
        "condiciones_json": p.condiciones_json,
        "fecha_creado":   p.fecha_creado.isoformat() if p.fecha_creado else None,
    }

@router.get("/planes")
async def get_planes(
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Lista los planes de viaje del usuario autenticado."""
    result = await db.execute(
        select(PlanViaje)
        .where(PlanViaje.id_usuario == current_user.id_usuario)
        .order_by(PlanViaje.fecha_creado.desc())
    )
    return [_plan_to_dict(p) for p in result.scalars().all()]

@router.post("/planes")
async def crear_plan(
    req: PlanCreate,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Crea un nuevo plan de viaje."""
    if not get_puerto(req.puerto_id):
        raise HTTPException(status_code=404, detail=f"Puerto '{req.puerto_id}' no encontrado.")
    await _validar_embarcacion_propia(db, req.id_embarcacion, current_user)
    nuevo = PlanViaje(
        nombre_viaje     = req.nombre_viaje,
        puerto_id        = req.puerto_id,
        especie          = _validar_especie(req.especie),
        fecha_salida     = req.fecha_salida,
        hora_salida      = req.hora_salida,
        id_embarcacion   = req.id_embarcacion or None,
        combustible_pct  = req.combustible_pct,
        notas            = req.notas,
        condiciones_json = req.condiciones_json,
        id_usuario       = current_user.id_usuario,
    )
    db.add(nuevo)
    await db.commit()
    return _plan_to_dict(nuevo)

@router.patch("/planes/{id_plan}/estado")
async def actualizar_estado_plan(
    id_plan: int,
    req: PlanEstadoUpdate,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Actualiza el estado de un plan (PLANIFICADO / COMPLETADO / CANCELADO)."""
    result = await db.execute(
        select(PlanViaje).where(
            PlanViaje.id == id_plan,
            PlanViaje.id_usuario == current_user.id_usuario
        )
    )
    plan = result.scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Plan no encontrado")
    plan.estado = req.estado
    await db.commit()
    return {"id": plan.id, "estado": plan.estado}

@router.delete("/planes/{id_plan}")
async def eliminar_plan(
    id_plan: int,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Elimina un plan de viaje."""
    result = await db.execute(
        select(PlanViaje).where(
            PlanViaje.id == id_plan,
            PlanViaje.id_usuario == current_user.id_usuario
        )
    )
    plan = result.scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Plan no encontrado")
    await db.delete(plan)
    await db.commit()
    return {"mensaje": "Plan eliminado", "id": id_plan}


# --- MANTENIMIENTOS ---
class MantenimientoCreate(BaseModel):
    id_embarcacion:   str = Field(min_length=1)
    fecha:            date
    tipo:             _texto(50) = "PREVENTIVO"
    descripcion:      _texto(500, 1)
    costo:            float = Field(0.0, ge=0, le=100_000_000)
    proxima_revision: Optional[date] = None

    @field_validator("proxima_revision", mode="before")
    @classmethod
    def _vacio_es_sin_fecha(cls, v):
        return v or None   # el formulario envía '' si no se eligió fecha

@router.get("/mantenimientos")
async def get_mantenimientos(
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Lista los registros de mantenimiento del usuario."""
    result = await db.execute(
        select(Mantenimiento)
        .where(Mantenimiento.id_usuario == current_user.id_usuario)
        .order_by(Mantenimiento.fecha_creado.desc())
    )
    items = result.scalars().all()
    return [
        {
            "id":                 m.id,
            "id_embarcacion":     m.id_embarcacion,
            "nombre_embarcacion": m.nombre_embarcacion,
            "fecha":              m.fecha,
            "tipo":               m.tipo,
            "descripcion":        m.descripcion,
            "costo":              m.costo,
            "proxima_revision":   m.proxima_revision,
        }
        for m in items
    ]

@router.post("/mantenimientos")
async def crear_mantenimiento(
    req: MantenimientoCreate,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Registra un nuevo mantenimiento para una embarcación."""
    await _validar_embarcacion_propia(db, req.id_embarcacion, current_user)
    barco = await db.get(Embarcacion, req.id_embarcacion)   # ya cargado: no vuelve a consultar
    nuevo = Mantenimiento(
        id_embarcacion     = req.id_embarcacion,
        nombre_embarcacion = barco.nombre,
        fecha              = req.fecha.isoformat(),
        tipo               = req.tipo,
        descripcion        = req.descripcion,
        costo              = req.costo,
        proxima_revision   = req.proxima_revision.isoformat() if req.proxima_revision else None,
        id_usuario         = current_user.id_usuario,
    )
    db.add(nuevo)
    await db.commit()
    return {"id": nuevo.id, "mensaje": "Mantenimiento registrado"}

@router.delete("/mantenimientos/{id_mant}")
async def eliminar_mantenimiento(
    id_mant: int,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Elimina un registro de mantenimiento."""
    result = await db.execute(
        select(Mantenimiento).where(
            Mantenimiento.id == id_mant,
            Mantenimiento.id_usuario == current_user.id_usuario
        )
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    await db.delete(item)
    await db.commit()
    return {"mensaje": "Mantenimiento eliminado", "id": id_mant}


# --- PERFIL EXTENDIDO ---
class PerfilUpdate(BaseModel):
    zona_habitual:    Optional[_texto(20)]  = None
    tipo_pescador:    Optional[_texto(50)]  = None
    anos_experiencia: Optional[int]   = Field(None, ge=0, le=80)
    licencia_pesca:   Optional[_texto(100)] = None
    telefono:         Telefono        = None
    contacto_emergencia: Telefono     = None
    avisos_whatsapp:  Optional[bool]  = None

@router.get("/perfil")
async def get_perfil(
    current_user: Usuario = Depends(get_current_user),
):
    """Retorna el perfil extendido del usuario autenticado."""
    return {
        "id_usuario":       current_user.id_usuario,
        "username":         current_user.username,
        "nombre_completo":  current_user.nombre_completo,
        "rol":              _rol(current_user),
        "zona_habitual":    current_user.zona_habitual,
        "tipo_pescador":    current_user.tipo_pescador,
        "anos_experiencia": current_user.anos_experiencia,
        "licencia_pesca":   current_user.licencia_pesca,
        "telefono":         current_user.telefono,
        "contacto_emergencia": current_user.contacto_emergencia,
        "avisos_whatsapp":  bool(current_user.avisos_whatsapp),
    }

@router.patch("/perfil")
async def actualizar_perfil(
    req: PerfilUpdate,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Actualiza los datos extendidos del perfil del usuario."""
    for field, value in req.model_dump(exclude_none=True).items():
        setattr(current_user, field, value)
    if current_user.avisos_whatsapp and not (current_user.telefono and current_user.zona_habitual):
        raise HTTPException(status_code=422, detail="Para recibir avisos necesitas teléfono y puerto habitual")
    await db.commit()
    return {"mensaje": "Perfil actualizado correctamente"}


# --- RANKINGS ---
@router.get("/rankings")
async def get_rankings(db: AsyncSession = Depends(get_db)):
    """Top pescadores por captura real total, rutas y km navegados."""
    total = sqlfunc.sum(HistorialRuta.captura_real_tm)
    filas = await db.execute(
        select(
            Usuario.id_usuario, Usuario.nombre_completo, total,
            sqlfunc.count(), sqlfunc.coalesce(sqlfunc.sum(HistorialRuta.distancia_total_km), 0),
            sqlfunc.max(HistorialRuta.captura_real_tm),
        )
        .join(Usuario, HistorialRuta.id_usuario == Usuario.id_usuario)
        .where(HistorialRuta.captura_real_tm.isnot(None), Usuario.rol != "DEMO")
        .group_by(Usuario.id_usuario, Usuario.nombre_completo)
        .order_by(total.desc())
        .limit(10)
    )
    return {"ranking": [
        {
            "posicion":       i,
            "id_usuario":     id_usuario,
            "nombre":         nombre,
            "total_capturas": round(captura, 2),
            "total_rutas":    rutas,
            "total_km":       round(km, 1),
            "mejor_captura":  mejor,
        }
        for i, (id_usuario, nombre, captura, rutas, km, mejor) in enumerate(filas.all(), 1)
    ]}


# --- CHAT / MENSAJES COMUNIDAD ---
class MensajeCreate(BaseModel):
    texto: _texto(500, 1)
    tipo:  Literal["GENERAL", "ALERTA", "PREGUNTA", "OFERTA"] = "GENERAL"


def _mensaje_a_dict(m: MensajeComunidad) -> dict:
    return {
        "id":         m.id,
        "texto":      m.texto,
        "tipo":       m.tipo,
        "autor":      m.autor,
        "id_usuario": m.id_usuario,
        "fecha":      m.fecha.isoformat() if m.fecha else None,
    }


async def _ultimos_mensajes(db: AsyncSession) -> list[dict]:
    result = await db.execute(select(MensajeComunidad).order_by(MensajeComunidad.fecha.desc()).limit(50))
    return [_mensaje_a_dict(m) for m in reversed(result.scalars().all())]

@router.get("/mensajes")
async def get_mensajes(db: AsyncSession = Depends(get_db)):
    """Últimos 50 mensajes del chat comunitario."""
    return await _ultimos_mensajes(db)

@router.post("/mensajes")
@limiter.limit("10/minute")
async def crear_mensaje(
    request: Request,
    req: MensajeCreate,
    current_user: Usuario = Depends(cuenta_real),
    db: AsyncSession = Depends(get_db)
):
    """Publica un mensaje en el chat comunitario."""
    nuevo = MensajeComunidad(
        texto      = req.texto,
        tipo       = req.tipo,
        autor      = current_user.nombre_completo or current_user.username,
        id_usuario = current_user.id_usuario,
    )
    db.add(nuevo)
    await db.commit()
    payload = _mensaje_a_dict(nuevo)
    # Difundir a todos los clientes WebSocket conectados
    await chat_manager.broadcast({"type": "mensaje", **payload})
    return payload


@router.delete("/mensajes/{id_mensaje}")
async def eliminar_mensaje(
    id_mensaje: int,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Elimina un mensaje propio y lo quita de los chats abiertos."""
    borrado = await db.execute(delete(MensajeComunidad).where(
        MensajeComunidad.id == id_mensaje, MensajeComunidad.id_usuario == current_user.id_usuario
    ))
    if not borrado.rowcount:
        raise HTTPException(status_code=404, detail="Mensaje no encontrado")
    await db.commit()
    await chat_manager.broadcast({"type": "borrado", "id": id_mensaje})
    return {"mensaje": "Mensaje eliminado", "id": id_mensaje}


# --- WEBSOCKET CHAT EN TIEMPO REAL ---

@router.websocket("/ws/chat")
async def websocket_chat(websocket: WebSocket):
    """
    WebSocket para el chat comunitario en tiempo real.
    Al conectar envía el historial reciente. Luego emite nuevos mensajes vía broadcast.
    """
    await chat_manager.connect(websocket)
    try:
        # Sesión propia y corta: con Depends(get_db) cada chat abierto retendría una conexión a la base
        async with AsyncSessionLocal() as db:
            mensajes = await _ultimos_mensajes(db)
        await websocket.send_json({"type": "history", "mensajes": mensajes})
        # Mantener conexión viva — escuchar pings
        while True:
            data = await websocket.receive_json()
            if data.get("type") == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        chat_manager.disconnect(websocket)
    except Exception:
        chat_manager.disconnect(websocket)


# --- MAREAS ---

@router.get("/mareas")
async def get_mareas(
    lat: float = Query(..., examples=[-9.07]),
    lon: float = Query(..., examples=[-78.59]),
):
    """
    Pronóstico de olas y mareas para las próximas 24 h en un punto GPS.
    Fuente: Open-Meteo Marine API (gratuito, sin API key).
    """
    try:
        from services.mareas_service import obtener_mareas
        return await obtener_mareas(lat, lon)
    except Exception as exc:
        logger.exception("Error en /mareas lat=%s lon=%s", lat, lon)
        raise HTTPException(status_code=500, detail="Error al obtener datos de mareas")


# --- VEDAS PESQUERAS ---

@router.get("/vedas")
async def get_vedas(
    especie: Optional[str]  = Query(None, description="Una especie; sin ella se devuelven todas"),
    fecha:   Optional[date] = Query(None, description="YYYY-MM-DD; hoy si no se indica"),
    lat:     float          = Query(-9.0, ge=-90, le=90),
    bodega:  float          = Query(15.0, gt=0, description="TM de bodega del barco"),
):
    """Situación legal de cada especie para una fecha, zona y tamaño de barco, con su norma."""
    especies = [_validar_especie(especie)] if especie else sorted(ESPECIES_VALIDAS)
    return {"temporadas": [estado_pesca(e, fecha, lat, bodega) for e in especies]}


# --- AVISTAMIENTO CON FOTO ---

@router.post("/avistamientos/con-foto")
async def crear_avistamiento_con_foto(
    especie:     str        = Form(...),
    zona:        _texto(100, 1) = Form(...),
    descripcion: _texto(500, 1) = Form(...),
    foto:        UploadFile = File(None),
    current_user: Usuario   = Depends(cuenta_real),
    db: AsyncSession        = Depends(get_db),
):
    """Publica un avistamiento con foto opcional (JPEG, PNG, WebP o GIF, máx. 2 MB). Usa multipart/form-data."""
    contenido = await foto.read(MAX_IMG_BYTES + 1) if foto and foto.filename else None
    if contenido is not None and len(contenido) > MAX_IMG_BYTES:
        raise HTTPException(status_code=400, detail="La imagen supera el límite de 2 MB.")
    # El tipo sale del contenido real, nunca de lo que declara el cliente
    tipo = _tipo_imagen(contenido) if contenido is not None else None
    if contenido is not None and tipo is None:
        raise HTTPException(status_code=400, detail="El archivo no es una imagen válida.")

    nuevo = Avistamiento(
        especie     = _validar_especie(especie),
        zona        = zona,
        descripcion = descripcion,
        id_usuario  = current_user.id_usuario,
    )
    db.add(nuevo)
    if tipo:
        await db.flush()   # asigna el id que usa la dirección de la foto
        nuevo.foto_url = f"/api/v2/avistamientos/{nuevo.id}/foto"
        db.add(FotoAvistamiento(id_avistamiento=nuevo.id, contenido=contenido, tipo=tipo))
    await db.commit()
    return _avistamiento_a_dict(nuevo)


# --- FISHSCORE TENDENCIA ---

@router.get("/fishscore/tendencia")
async def get_fishscore_tendencia(
    especie:  str          = Query("ANCHOVETA"),
    limite:   int          = Query(20, ge=5, le=50),
    db: AsyncSession       = Depends(get_db),
):
    """
    Retorna los últimos registros de fish_score_promedio del historial
    para una especie, ordenados por fecha. Útil para mostrar tendencia.
    """
    result = await db.execute(
        select(HistorialRuta)
        .where(
            HistorialRuta.especie_objetivo == especie.upper(),
            HistorialRuta.fish_score_promedio.isnot(None),
        )
        .order_by(HistorialRuta.fecha_calculo.desc())
        .limit(limite)
    )
    rutas = result.scalars().all()[::-1]   # los más recientes, en orden cronológico

    puntos = [
        {
            "fecha":       r.fecha_calculo.isoformat() if r.fecha_calculo else None,
            "fish_score":  round(r.fish_score_promedio, 1),
            "carga_tm":    r.carga_estimada_tm,
            "distancia_km": r.distancia_total_km,
        }
        for r in rutas
    ]

    promedio = (
        round(sum(p["fish_score"] for p in puntos) / len(puntos), 1)
        if puntos else None
    )

    return {
        "especie":  especie.upper(),
        "total":    len(puntos),
        "promedio": promedio,
        "puntos":   puntos,
    }


# --- AIS — TRÁFICO DE EMBARCACIONES CERCANAS ---

@router.get("/capacidades")
async def get_capacidades():
    """Servicios opcionales activos en este servidor, para no mostrar botones que no harían nada."""
    from services.ais_service import ais_disponible
    from services.whatsapp_service import whatsapp_disponible
    return {"ais": ais_disponible(), "whatsapp": whatsapp_disponible()}


@router.get("/ais/cercanos")
async def get_ais_cercanos(
    lat:    float = Query(..., examples=[-9.07]),
    lon:    float = Query(..., examples=[-78.59]),
    radio:  float = Query(50.0, gt=0, le=500, description="Radio de búsqueda en km"),
):
    """Barcos vistos por AIS en la última media hora. Requiere AISSTREAM_API_KEY."""
    from services.ais_service import ais_disponible, cercanos
    return {"disponible": ais_disponible(), "vessels": cercanos(lat, lon, radio)}


@router.get("/ais/cobertura")
async def get_ais_cobertura():
    """Barcos recibidos cerca de cada puerto: mide si aisstream tiene antenas en el Perú."""
    from services.ais_service import cobertura
    return cobertura()


# --- AVISO DE MAR PARA MAÑANA ---

@router.get("/avisos/manana")
async def get_aviso_manana(puerto_id: str = Query(...)):
    """El mismo texto que se envía por WhatsApp: a qué hora habrá buen mar mañana."""
    from services.avisos_service import aviso_de_manana
    if not get_puerto(puerto_id):
        raise HTTPException(status_code=404, detail="Puerto no encontrado")
    return {"aviso": await aviso_de_manana(puerto_id)}


# --- FLOTA MULTI-EMBARCACION ---

class FlotaOptimaRequest(BaseModel):
    id_puerto:        str
    especie:          str           = "ANCHOVETA"
    combustible_pct:  float         = Field(1.0, allow_inf_nan=False)
    id_embarcaciones: List[str]     = Field(min_length=1, max_length=50)     # IDs de las embarcaciones a optimizar juntas
    top_zonas:        int           = Field(5, ge=1, le=MAX_PARADAS)   # zonas por barco
    fecha:            Optional[date] = None

@router.post("/flota/optimizar")
@limiter.limit("5/minute")
async def optimizar_flota(
    request:      Request,
    req:          FlotaOptimaRequest,
    current_user: Usuario          = Depends(get_current_user),
    db:           AsyncSession     = Depends(get_db),
):
    """
    Reparte las mejores zonas entre varios barcos: cada uno recibe un sector propio,
    a su alcance y donde su bodega tiene permitido pescar la especie.
    """
    if not req.id_embarcaciones:
        raise HTTPException(status_code=400, detail="Debes incluir al menos una embarcación.")
    if len(req.id_embarcaciones) > 10:
        raise HTTPException(status_code=400, detail="Máximo 10 embarcaciones por optimización.")

    puerto = get_puerto(req.id_puerto)
    if not puerto:
        raise HTTPException(status_code=404, detail=f"Puerto '{req.id_puerto}' no encontrado.")

    especie = _validar_especie(req.especie)
    combustible_pct = max(0.1, min(1.0, req.combustible_pct))

    # Cargar embarcaciones del usuario
    result = await db.execute(
        select(Embarcacion).where(
            Embarcacion.id_embarcacion.in_(req.id_embarcaciones),
            Embarcacion.owner_id == current_user.id_usuario,
        )
    )
    barcos = result.scalars().all()
    if not barcos:
        raise HTTPException(status_code=404, detail="No se encontraron embarcaciones del usuario.")
    await db.commit()   # libera la conexión durante el cálculo

    try:
        clima = await obtener_condiciones_mar(puerto["lat"], puerto["lon"])
        if not clima["navegacion_segura"]:
            return {"status": "BLOQUEADO", "alerta": clima["alerta"], "mensaje": _mensaje_bloqueo(clima), "asignaciones": []}

        altura_olas = clima["mar"]["altura_olas_m"]
        radios = {
            b.id_embarcacion: calcular_radio_km(b.velocidad_promedio, b.autonomia_horas, combustible_pct)
            for b in barcos
        }
        puntos = zonas_alcanzables(puerto, max(radios.values()))
        puntos.sort(key=lambda p: p["distancia_km"])
        scored = await calcular_scores_zona(puntos[:MAX_ZONAS_EVALUADAS], especie, puerto["lat"], puerto["lon"])

        # El de menor alcance elige primero: los demás pueden irse más lejos
        usadas: set[tuple] = set()
        zonas_por_barco = {}
        for barco in sorted(barcos, key=lambda b: radios[b.id_embarcacion]):
            libres = [
                z for z in zonas_permitidas(scored, especie, req.fecha, barco.capacidad_bodega)
                if (z["lat"], z["lon"]) not in usadas
                and z["distancia_km"] <= radios[barco.id_embarcacion]
                and z.get("navegacion_segura", True)
            ]
            if not libres:
                zonas_por_barco[barco.id_embarcacion] = []
                continue
            # Sector: la mejor zona libre y las vecinas con mejor puntaje, para que los barcos no se crucen
            ancla = libres[0]
            sector = sorted(
                libres,
                key=lambda z: haversine_km(ancla["lat"], ancla["lon"], z["lat"], z["lon"]) - z["fish_score"],
            )[:req.top_zonas]
            usadas |= {(z["lat"], z["lon"]) for z in sector}
            zonas_por_barco[barco.id_embarcacion] = sector

        corrientes = await obtener_corrientes(list(usadas))
        asignaciones = []
        for barco in barcos:
            zonas_barco = zonas_por_barco[barco.id_embarcacion]
            temporada = estado_pesca(especie, req.fecha, puerto["lat"], barco.capacidad_bodega)
            resultado = None
            if zonas_barco:
                resultado = optimizar_ruta(
                    puerto=puerto,
                    zonas=zonas_barco,
                    embarcacion={
                        "velocidad_promedio": barco.velocidad_promedio,
                        "consumo_hora":       barco.consumo_hora,
                        "autonomia_horas":    barco.autonomia_horas,
                        "capacidad_bodega":   barco.capacidad_bodega,
                        "anio_fabricacion":   barco.anio_fabricacion,
                        "tripulacion_max":    barco.tripulacion_max,
                    },
                    combustible_pct=combustible_pct,
                    especie=especie,
                    altura_olas=altura_olas,
                    corrientes=corrientes,
                    max_paradas=req.top_zonas,
                )
            asignaciones.append({
                "id_embarcacion":  barco.id_embarcacion,
                "nombre":          barco.nombre,
                "zonas_asignadas": resultado["zonas_visitadas"] if resultado else 0,
                "temporada":       temporada,
                "motivo": None if resultado else (
                    temporada["detalle"] if temporada["en_veda"]
                    else "No quedan zonas a su alcance con este combustible."
                ),
                "resultado":       resultado,
            })

        rutas = [a["resultado"] for a in asignaciones if a["resultado"]]
        return {
            "status":        "OK",
            "alerta":        clima["alerta"],
            "embarcaciones": len(barcos),
            "combustible_total_l": round(sum(x["combustible_usado_l"] for x in rutas), 1),
            "asignaciones":  asignaciones,
        }

    except HTTPException:
        raise
    except Exception:
        logger.exception("Error en /flota/optimizar puerto=%s", req.id_puerto)
        raise HTTPException(status_code=500, detail="Error al optimizar la flota")


# ═══════════════════════════════════════════════════════════════════
# CACHÉ REDIS EN /condiciones Y /puertos
# ═══════════════════════════════════════════════════════════════════

@router.get("/condiciones/cached")
async def get_condiciones_cached(
    lat:     float = Query(...),
    lon:     float = Query(...),
    especie: str   = Query("ANCHOVETA"),
):
    """Condiciones con Redis cache TTL 10 min — evita llamadas repetidas a ERDDAP."""
    _key = f"condiciones:{round(lat,2)}:{round(lon,2)}:{especie.upper()}"
    try:
        from cache.redis_cache import cache_get, cache_set
        cached = cache_get(_key)
        if cached:
            return {**cached, "_from_cache": True}
    except Exception:
        pass

    try:
        clima, ocean = await asyncio.gather(
            obtener_condiciones_mar(lat, lon),
            obtener_datos_zona(lat, lon, especie),
        )
        result = {
            "zona":      {"latitud": lat, "longitud": lon, "especie": especie},
            "clima":     clima,
            "oceanografia": ocean,
            "fish_score_preliminar": _score_sin_distancia(ocean, clima),
        }
        try:
            from cache.redis_cache import cache_set
            cache_set(_key, result, 600)   # TTL 10 min
        except Exception:
            pass
        return result
    except Exception as e:
        logger.exception("Error en /condiciones/cached lat=%s lon=%s", lat, lon)
        raise HTTPException(status_code=500, detail="Error al obtener condiciones")


# ═══════════════════════════════════════════════════════════════════
# SOS — EMERGENCIA EN MAR
# ═══════════════════════════════════════════════════════════════════

class SOSRequest(BaseModel):
    lat:     float = Field(ge=-90, le=90)
    lon:     float = Field(ge=-180, le=180)
    mensaje: Optional[str] = None

@router.post("/sos")
@limiter.limit("3/minute")
async def enviar_sos(
    request: Request,
    req: SOSRequest,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession      = Depends(get_db),
):
    """
    Envía alerta SOS con coordenadas GPS del pescador.
    Registra el evento en BD y envía WhatsApp al contacto de emergencia del perfil.
    NO avisa a la Capitanía de Puerto. Si no se envió, 'motivo' indica la causa:
    SIN_CONTACTO o ENVIO_FALLIDO.
    """
    from models import EventoSOS
    evento = EventoSOS(
        id_usuario = current_user.id_usuario,
        lat        = req.lat,
        lon        = req.lon,
        mensaje    = req.mensaje[:300] if req.mensaje else None,
        enviado_ok = False,
    )
    db.add(evento)
    await db.commit()   # el SOS queda registrado aunque falle el envío

    contacto = (current_user.contacto_emergencia or "").strip()
    enviado = False
    try:
        from services.whatsapp_service import enviar_alerta_whatsapp
        nombre   = current_user.nombre_completo or current_user.username
        maps_url = f"https://www.google.com/maps?q={req.lat},{req.lon}"
        msg = (
            f"🚨 EMERGENCIA SOS — FishRoute Pro\n"
            f"Pescador: {nombre}\n"
            f"Teléfono: {current_user.telefono or 'no registrado'}\n"
            f"Posición: {req.lat:.4f}, {req.lon:.4f}\n"
            f"Mapa: {maps_url}\n"
        )
        if req.mensaje:
            msg += f"Mensaje: {req.mensaje}\n"

        if contacto:
            enviado = await asyncio.to_thread(enviar_alerta_whatsapp, contacto, msg)
    except Exception as exc:
        logger.warning("WhatsApp SOS falló: %s", exc)

    evento.enviado_ok = enviado
    await db.commit()

    return {
        "sos_registrado": True,
        "whatsapp_enviado": enviado,
        "motivo": None if enviado else ("ENVIO_FALLIDO" if contacto else "SIN_CONTACTO"),
        "lat": req.lat,
        "lon": req.lon,
        "maps_url": f"https://www.google.com/maps?q={req.lat},{req.lon}",
    }


# ═══════════════════════════════════════════════════════════════════
# BITÁCORA DE CAPTURAS
# ═══════════════════════════════════════════════════════════════════

class BitacoraCreate(BaseModel):
    especie:        str
    kilos:          float = Field(ge=0, le=1_000_000)   # 0 = salida sin captura
    id_ruta:        Optional[IdFila] = None   # ruta calculada de la que se regresa
    lat:            Optional[float] = Field(None, ge=-90, le=90)
    lon:            Optional[float] = Field(None, ge=-180, le=180)
    zona_nombre:    Optional[_texto(100)] = None
    precio_kg:      Optional[float] = Field(None, ge=0, le=100_000)
    condicion_mar:  Optional[_texto(20)] = None   # BUENO / REGULAR / MALO
    id_embarcacion: Optional[str]   = None
    notas:          Optional[_texto(500)] = None

@router.get("/bitacora")
async def get_bitacora(
    pagina:  int = Query(1, ge=1),
    limite:  int = Query(20, ge=5, le=100),
    especie: Optional[str] = Query(None),
    current_user: Usuario  = Depends(get_current_user),
    db: AsyncSession        = Depends(get_db),
):
    """Historial de capturas del usuario. Paginado, filtrable por especie."""
    q = (
        select(BitacoraCapturas)
        .where(BitacoraCapturas.id_usuario == current_user.id_usuario)
        .order_by(BitacoraCapturas.fecha.desc())
    )
    if especie:
        q = q.where(BitacoraCapturas.especie == especie.upper())

    total_result = await db.execute(select(sqlfunc.count()).select_from(q.subquery()))
    total = total_result.scalar() or 0

    q = q.offset((pagina - 1) * limite).limit(limite)
    result = await db.execute(q)
    items = result.scalars().all()

    return {
        "total":   total,
        "pagina":  pagina,
        "limite":  limite,
        "paginas": -(-total // limite),   # ceil division
        "capturas": [
            {
                "id":            c.id,
                "id_ruta":       c.id_ruta,
                "especie":       c.especie,
                "kilos":         c.kilos,
                "ingreso_estimado": round(c.kilos * c.precio_kg, 2) if c.precio_kg else None,
                "zona_nombre":   c.zona_nombre,
                "lat":           c.lat,
                "lon":           c.lon,
                "condicion_mar": c.condicion_mar,
                "notas":         c.notas,
                "id_embarcacion": c.id_embarcacion,
                "fecha":         c.fecha.isoformat() if c.fecha else None,
            }
            for c in items
        ],
    }

@router.post("/bitacora")
async def crear_entrada_bitacora(
    req: BitacoraCreate,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession      = Depends(get_db),
):
    """
    Registra una captura. Con 'id_ruta' también cierra esa ruta: su captura real
    alimenta los reportes y las próximas estimaciones. Repetirla corrige la entrada anterior.
    """
    especie, id_embarcacion = _validar_especie(req.especie), req.id_embarcacion
    if req.id_ruta is not None:
        ruta = (await db.execute(
            select(HistorialRuta).where(HistorialRuta.id_ruta == req.id_ruta, _rutas_de(current_user))
        )).scalar_one_or_none()
        if not ruta:
            raise HTTPException(status_code=404, detail="Ruta no encontrada")
        ruta.captura_real_tm = req.kilos / 1000
        id_embarcacion = ruta.id_embarcacion or id_embarcacion
    await _validar_embarcacion_propia(db, id_embarcacion, current_user)
    nueva = None
    if req.id_ruta is not None:
        nueva = await db.scalar(select(BitacoraCapturas).where(BitacoraCapturas.id_ruta == req.id_ruta))
    if nueva is None:
        nueva = BitacoraCapturas(id_usuario=current_user.id_usuario)
        db.add(nueva)
    datos = {**req.model_dump(exclude_none=True), "especie": especie, "id_embarcacion": id_embarcacion}
    for campo, valor in datos.items():
        setattr(nueva, campo, valor)
    await db.commit()
    return {
        "id":            nueva.id,
        "especie":       nueva.especie,
        "kilos":         nueva.kilos,
        "ingreso_estimado": round(nueva.kilos * nueva.precio_kg, 2) if nueva.precio_kg else None,
        "zona_nombre":   nueva.zona_nombre,
        "fecha":         nueva.fecha.isoformat() if nueva.fecha else None,
        "mensaje":       "Captura registrada en bitácora",
    }

@router.delete("/bitacora/{id_captura}")
async def eliminar_entrada_bitacora(
    id_captura: int,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession      = Depends(get_db),
):
    """Elimina una entrada de la bitácora propia."""
    result = await db.execute(
        select(BitacoraCapturas).where(
            BitacoraCapturas.id == id_captura,
            BitacoraCapturas.id_usuario == current_user.id_usuario,
        )
    )
    entrada = result.scalar_one_or_none()
    if not entrada:
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    if entrada.id_ruta is not None:   # la ruta vuelve a quedar pendiente de registrar
        ruta = await db.get(HistorialRuta, entrada.id_ruta)
        if ruta:
            ruta.captura_real_tm = None
    await db.delete(entrada)
    await db.commit()
    return {"mensaje": "Registro eliminado", "id": id_captura}


@router.get("/bitacora/resumen")
async def get_bitacora_resumen(
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession      = Depends(get_db),
):
    """Resumen de capturas: total kg, ingresos, por especie, última semana."""
    from datetime import timedelta
    result = await db.execute(
        select(BitacoraCapturas)
        .where(BitacoraCapturas.id_usuario == current_user.id_usuario)
        .order_by(BitacoraCapturas.fecha.desc())
        .limit(200)
    )
    capturas = result.scalars().all()
    if not capturas:
        return {"total_kg": 0, "total_ingresos": 0, "por_especie": [], "ultimos_7_dias_kg": 0}

    hace_7 = datetime.utcnow() - timedelta(days=7)
    por_especie: dict = {}
    total_kg = 0.0
    total_ingresos = 0.0
    ultimos_7 = 0.0

    for c in capturas:
        total_kg += c.kilos
        if c.precio_kg:
            total_ingresos += c.kilos * c.precio_kg
        if c.fecha and c.fecha.replace(tzinfo=None) >= hace_7:
            ultimos_7 += c.kilos
        esp = c.especie
        if esp not in por_especie:
            por_especie[esp] = {"especie": esp, "kg": 0.0, "salidas": 0}
        por_especie[esp]["kg"]     += c.kilos
        por_especie[esp]["salidas"] += 1

    return {
        "total_kg":         round(total_kg, 1),
        "total_ingresos":   round(total_ingresos, 2),
        "ultimos_7_dias_kg": round(ultimos_7, 1),
        "por_especie":      sorted(por_especie.values(), key=lambda x: x["kg"], reverse=True),
    }


# ═══════════════════════════════════════════════════════════════════
# PAGINACIÓN — /avistamientos con pagina y limite
# ═══════════════════════════════════════════════════════════════════

@router.get("/avistamientos/feed")
async def get_avistamientos_feed(
    pagina:  int = Query(1, ge=1),
    limite:  int = Query(20, ge=5, le=100),
    especie: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Feed paginado de avistamientos con foto incluida."""
    q = select(Avistamiento).order_by(Avistamiento.fecha.desc())
    if especie:
        q = q.where(Avistamiento.especie == especie.upper())

    total_r = await db.execute(select(sqlfunc.count()).select_from(q.subquery()))
    total   = total_r.scalar() or 0

    result = await db.execute(q.offset((pagina - 1) * limite).limit(limite))
    items  = result.scalars().all()

    return {
        "total":   total,
        "pagina":  pagina,
        "paginas": -(-total // limite),
        "avistamientos": [
            _avistamiento_a_dict(a) for a in items
        ],
    }


# ═══════════════════════════════════════════════════════════════════
# ONBOARDING — marcar primer setup como completo
# ═══════════════════════════════════════════════════════════════════

class OnboardingData(BaseModel):
    zona_habitual:    _texto(20, 1)
    tipo_pescador:    Optional[_texto(50)] = None
    anos_experiencia: Optional[int] = Field(None, ge=0, le=80)

@router.post("/onboarding/completar")
async def completar_onboarding(
    req: OnboardingData,
    current_user: Usuario = Depends(get_current_user),
    db: AsyncSession      = Depends(get_db),
):
    """Guarda los datos de configuración inicial y marca onboarding como completo."""
    current_user.zona_habitual  = req.zona_habitual
    current_user.tipo_pescador  = req.tipo_pescador or current_user.tipo_pescador
    if req.anos_experiencia is not None:
        current_user.anos_experiencia = req.anos_experiencia
    current_user.onboarding_completo = True
    await db.commit()
    return {"onboarding_completo": True, "zona_habitual": req.zona_habitual}

@router.get("/onboarding/estado")
async def estado_onboarding(
    current_user: Usuario = Depends(get_current_user),
):
    """Verifica si el usuario ya completó el onboarding inicial."""
    return {
        "onboarding_completo": getattr(current_user, "onboarding_completo", False) or False,
        "tiene_telefono":      bool(current_user.telefono),
        "tiene_zona":          bool(current_user.zona_habitual),
    }


# ═══════════════════════════════════════════════════════════════════
# CONTACTO — solicitudes de demostración de la página pública
# ═══════════════════════════════════════════════════════════════════

class ContactoCreate(BaseModel):
    nombre:        _texto(100, 2)
    telefono:      Annotated[_texto(20, 1), AfterValidator(_telefono_valido)]
    correo:        Optional[_texto(120)] = None
    puerto:        Optional[_texto(20)]  = None
    embarcaciones: Optional[int] = Field(None, ge=1, le=10_000)
    mensaje:       Optional[_texto(1000)] = None
    acepta:        Literal[True]   # consentimiento para usar sus datos y responderle
    sitio_web:     str = ""        # campo invisible: solo lo rellenan los robots

    @field_validator("correo")
    @classmethod
    def _correo_valido(cls, v: Optional[str]) -> Optional[str]:
        if v and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", v):
            raise ValueError("El correo no es válido")
        return v or None

async def _crear_demo(db: AsyncSession, puerto: Optional[str]) -> dict:
    """Cuenta de demostración propia de cada visitante, con datos de ejemplo. Su sesión dura 24 horas."""
    usuario = Usuario(
        username            = f"demo-{uuid.uuid4().hex}",
        password_hash       = await asyncio.to_thread(auth.encriptar_password, secrets.token_urlsafe(32)),
        nombre_completo     = "Demostración",
        rol                 = "DEMO",
        zona_habitual       = puerto if puerto and get_puerto(puerto) else "CHIMBOTE",
        onboarding_completo = True,
    )
    db.add(usuario)
    await db.flush()
    barcos = [
        Embarcacion(
            id_embarcacion=f"D-{usuario.id_usuario}-{i}", nombre=nombre, capacidad_bodega=bodega,
            autonomia_horas=autonomia, velocidad_promedio=10.0, consumo_hora=consumo, owner_id=usuario.id_usuario,
        )
        for i, (nombre, bodega, autonomia, consumo) in enumerate(
            (("Santa Rosa (ejemplo)", 12, 48, 18), ("Don Lucho (ejemplo)", 28, 60, 24)), 1)
    ]
    db.add_all(barcos)
    await db.flush()
    # Tres regresos: con ellos la captura esperada ya se calcula
    db.add_all(
        BitacoraCapturas(
            id_usuario=usuario.id_usuario, id_embarcacion=barcos[0].id_embarcacion, especie="PERICO",
            kilos=kilos, precio_kg=9.0, notas="Dato de ejemplo",
        )
        for kilos in (1800, 2600, 2200)
    )
    return {
        "access_token":  auth.crear_access_token({"sub": usuario.username}),
        "token_type":    "bearer",
        "nombre":        usuario.nombre_completo,
        "rol":           usuario.rol,
        "id_usuario":    usuario.id_usuario,
        "zona_habitual": usuario.zona_habitual,
    }


@router.post("/contacto")
@limiter.limit("5/hour")
async def crear_solicitud_contacto(request: Request, req: ContactoCreate, db: AsyncSession = Depends(get_db)):
    """Guarda los datos de quien pide una demostración y le abre una. No requiere cuenta."""
    if req.sitio_web:
        return {"mensaje": "Solicitud recibida", "demo": None}
    db.add(SolicitudContacto(**req.model_dump(exclude={"acepta", "sitio_web"})))
    await db.commit()   # el contacto queda guardado aunque falle la demostración
    try:
        demo = await _crear_demo(db, req.puerto)
        await db.commit()
    except Exception:
        logger.exception("No se pudo crear la demostración")
        demo = None
    return {"mensaje": "Solicitud recibida", "demo": demo}

@router.get("/solicitudes")
async def get_solicitudes(_: Usuario = Depends(solo_admin), db: AsyncSession = Depends(get_db)):
    """Solicitudes de contacto, las más recientes primero. Solo administradores."""
    result = await db.execute(select(SolicitudContacto).order_by(SolicitudContacto.id.desc()).limit(200))
    return [
        {
            "id":            s.id,
            "nombre":        s.nombre,
            "telefono":      s.telefono,
            "correo":        s.correo,
            "puerto":        s.puerto,
            "embarcaciones": s.embarcaciones,
            "mensaje":       s.mensaje,
            "estado":        s.estado,
            "fecha":         s.fecha.isoformat() if s.fecha else None,
        }
        for s in result.scalars().all()
    ]

class SolicitudUpdate(BaseModel):
    estado: Literal["NUEVA", "CONTACTADA", "CERRADA"]

@router.patch("/solicitudes/{id_solicitud}")
async def actualizar_solicitud(
    id_solicitud: int, req: SolicitudUpdate, _: Usuario = Depends(solo_admin), db: AsyncSession = Depends(get_db)
):
    cambio = await db.execute(
        update(SolicitudContacto).where(SolicitudContacto.id == id_solicitud).values(estado=req.estado)
    )
    if not cambio.rowcount:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    await db.commit()
    return {"id": id_solicitud, "estado": req.estado}

@router.delete("/solicitudes/{id_solicitud}")
async def eliminar_solicitud(
    id_solicitud: int, _: Usuario = Depends(solo_admin), db: AsyncSession = Depends(get_db)
):
    """Borra los datos de la persona, por ejemplo si pide que se eliminen."""
    borrado = await db.execute(delete(SolicitudContacto).where(SolicitudContacto.id == id_solicitud))
    if not borrado.rowcount:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada")
    await db.commit()
    return {"mensaje": "Solicitud eliminada", "id": id_solicitud}
