"""Conexión compartida con Home Assistant.

El driver ``home_assistant`` de los accesorios (ver ``accessory_service.py``)
delega el encendido/apagado en la API REST de Home Assistant. Históricamente
cada accesorio guardaba su propia ``base_url`` + ``token`` + ``entity_id``:
obligaba a repetir las credenciales por accesorio y a teclear el ``entity_id``
a mano. Este módulo guarda la conexión (base_url + token) UNA sola vez y
expone un listado de entidades controlables, para poder darlas de alta sin
teclear ids (el caso típico: "acabo de instalar N enchufes y quiero
controlarlos").

Seguridad: el token nunca se devuelve por API (``public_connection`` lo omite
y solo dice si está configurado) y el archivo se guarda con permisos 0600
(mitiga el riesgo S-4 del SDD: secretos en texto plano).
"""

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

# Mismo patrón de ubicación que los demás archivos de datos del plugin
# (data/accessories/...). Ruta relativa al directorio de trabajo de NOPAL,
# fuera de la carpeta del plugin, igual que accessory_registry.json.
CONNECTION_PATH = Path("data/accessories/home_assistant.json")

HTTP_TIMEOUT = 8

# Dominios de Home Assistant que soportan los servicios turn_on/turn_off y por
# lo tanto se pueden controlar como un accesorio on/off. Quedan fuera los de
# solo lectura (sensor, binary_sensor, device_tracker...) que no tienen
# turn_on. No se pretende agotar la lista: cubre los enchufes/relés/luces de
# uso común y se amplía fácil si hace falta.
CONTROLLABLE_DOMAINS = (
    "switch",
    "light",
    "fan",
    "cover",
    "input_boolean",
    "automation",
    "siren",
)


def get_connection() -> Optional[Dict[str, str]]:
    """Conexión guardada {base_url, token}, o None si no hay o está dañada."""
    try:
        data = json.loads(CONNECTION_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    base_url = (data.get("base_url") or "").strip()
    token = (data.get("token") or "").strip()
    if not base_url or not token:
        return None
    return {"base_url": base_url, "token": token}


def save_connection(base_url: str, token: str) -> Dict[str, str]:
    """Guarda la conexión con escritura atómica y permisos 0600."""
    base_url = base_url.strip().rstrip("/")
    token = token.strip()
    CONNECTION_PATH.parent.mkdir(parents=True, exist_ok=True)
    # tempfile en el MISMO directorio garantiza que os.replace sea un rename
    # atómico (mismo filesystem), como pide la estrategia de persistencia del
    # SDD §16.3. mkstemp ya crea el archivo con 0600.
    fd, tmp = tempfile.mkstemp(
        dir=str(CONNECTION_PATH.parent), prefix=".home_assistant.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"base_url": base_url, "token": token}, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONNECTION_PATH)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    logger.info("Conexión a Home Assistant guardada: %s", base_url)
    return {"base_url": base_url, "token": token}


def clear_connection() -> None:
    try:
        CONNECTION_PATH.unlink()
    except OSError:
        pass


def public_connection() -> Dict[str, Any]:
    """Lo que puede ver el panel: la URL y si hay token, nunca el token."""
    connection = get_connection()
    if connection is None:
        return {"configured": False, "base_url": ""}
    return {"configured": True, "base_url": connection["base_url"]}


def list_entities() -> List[Dict[str, Any]]:
    """Entidades controlables (switch/light/... ) de la conexión guardada.

    Lanza ``ValueError`` con un mensaje apto para el usuario si no hay
    conexión, si Home Assistant no responde, o si la respuesta no es JSON.
    """
    connection = get_connection()
    if connection is None:
        raise ValueError("No hay una conexión a Home Assistant guardada")
    try:
        response = requests.get(
            f"{connection['base_url']}/api/states",
            headers={"Authorization": f"Bearer {connection['token']}"},
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        states = response.json()
    except requests.exceptions.RequestException as exc:
        raise ValueError(f"No se pudo consultar Home Assistant: {exc}") from exc
    except ValueError as exc:
        raise ValueError("Home Assistant respondió algo que no es JSON") from exc

    entities: List[Dict[str, Any]] = []
    for entity in states:
        if not isinstance(entity, dict):
            continue
        entity_id = entity.get("entity_id") or ""
        domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
        if domain not in CONTROLLABLE_DOMAINS:
            continue
        attributes = entity.get("attributes")
        name = attributes.get("friendly_name") if isinstance(attributes, dict) else None
        entities.append({
            "entity_id": entity_id,
            "name": (name or entity_id),
            "domain": domain,
            "state": entity.get("state"),
        })
    entities.sort(key=lambda e: (e["domain"], str(e["name"]).lower()))
    return entities
