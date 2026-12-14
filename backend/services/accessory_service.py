import asyncio
import json
import logging
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

import requests

from . import board_pinmap_service
from . import home_assistant_service
from .activity_log import log_event

logger = logging.getLogger(__name__)

REGISTRY_PATH = "accessory_registry.json"
HTTP_TIMEOUT = 5
# Segunda llamada por refresco (ver _probe_wifi_battery): más corta que
# HTTP_TIMEOUT para no duplicar la espera peor caso de cada placa.
BATTERY_HTTP_TIMEOUT = 2
NOPAL_BOARD_BAUD = 115200


# ── Drivers ──
#
# Cada accesorio IoT (extractor, ventilador, bomba, compresor...) habla uno
# de estos protocolos. "tasmota" es el recomendado por defecto para el
# usuario final: 100% local (sin depender de una nube ni de tener Home
# Assistant instalado), firmware maduro y barato de conseguir (enchufes tipo
# Sonoff flasheados), y confirma el estado real del relé en la respuesta en
# vez de asumir que si el HTTP no dio error el equipo obedeció.
# "home_assistant" es el de mayor alcance para quien YA tiene HA corriendo:
# en vez de escribir un driver por marca, delega en su API REST, que integra
# Tasmota, Shelly, Tuya, Zigbee, ESPHome, etc.
# "http_relay" es el genérico de respaldo: cualquier placa que prenda/apague
# pegándole a una URL propia, para equipos que no hablan el API de Tasmota.

def _tasmota_command(config: Dict[str, Any], action: str = "") -> str:
    base = f"Power{config['relay']}" if config.get("relay") else "Power"
    return f"{base} {action}".strip()


def _tasmota_power_key(config: Dict[str, Any]) -> str:
    return f"POWER{config['relay']}" if config.get("relay") else "POWER"


def _tasmota_request(config: Dict[str, Any], action: str = "") -> Optional[dict]:
    params = {"cmnd": _tasmota_command(config, action)}
    if config.get("username"):
        params["user"] = config["username"]
        params["password"] = config.get("password", "")
    try:
        response = requests.get(f"http://{config['host']}/cm", params=params, timeout=HTTP_TIMEOUT)
        response.raise_for_status()
        return response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        logger.debug(f"[{config.get('host')}] Tasmota sin respuesta: {e}")
        return None


def _tasmota_get_state(config: Dict[str, Any]) -> Optional[bool]:
    data = _tasmota_request(config)
    if data is None:
        return None
    return {"ON": True, "OFF": False}.get(data.get(_tasmota_power_key(config)))


def _tasmota_set_state(config: Dict[str, Any], on: bool) -> bool:
    # Se confirma contra el valor que Tasmota devuelve en la misma respuesta
    # (no solo que el HTTP no dio error) — un enchufe atascado o que rechazó
    # el comando responde 200 igual, pero con el estado sin cambiar.
    data = _tasmota_request(config, "On" if on else "Off")
    if data is None:
        return False
    return data.get(_tasmota_power_key(config)) == ("ON" if on else "OFF")


def _ha_credentials(config: Dict[str, Any]) -> tuple:
    """base_url y token del accesorio Home Assistant.

    Primero la config inline (accesorios dados de alta antes de la conexión
    compartida); si no traen credenciales, se resuelven de la conexión
    compartida (home_assistant_service). Devuelve (None, None) si no hay
    credenciales en ningún lado: el accesorio queda sin poder hablar con HA
    hasta que se guarde una conexión.
    """
    base_url = (config.get("base_url") or "").strip().rstrip("/")
    token = (config.get("token") or "").strip()
    if base_url and token:
        return base_url, token
    connection = home_assistant_service.get_connection()
    if connection is None:
        return None, None
    return connection["base_url"], connection["token"]


def _ha_get_state(config: Dict[str, Any]) -> Optional[bool]:
    base_url, token = _ha_credentials(config)
    if not base_url or not token:
        logger.warning(f"[{config.get('entity_id')}] Accesorio Home Assistant sin conexión configurada")
        return None
    try:
        response = requests.get(
            f"{base_url}/api/states/{config['entity_id']}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        state = response.json().get("state")
        return {"on": True, "off": False}.get(state)
    except (requests.exceptions.RequestException, ValueError) as e:
        logger.debug(f"[{config.get('entity_id')}] No se pudo leer estado (Home Assistant): {e}")
        return None


def _ha_set_state(config: Dict[str, Any], on: bool) -> bool:
    base_url, token = _ha_credentials(config)
    if not base_url or not token:
        logger.warning(f"[{config.get('entity_id')}] Accesorio Home Assistant sin conexión configurada")
        return False
    domain = config["entity_id"].split(".")[0]
    service = "turn_on" if on else "turn_off"
    try:
        response = requests.post(
            f"{base_url}/api/services/{domain}/{service}",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json={"entity_id": config["entity_id"]},
            timeout=HTTP_TIMEOUT,
        )
        return response.ok
    except requests.exceptions.RequestException as e:
        logger.warning(f"[{config.get('entity_id')}] Fallo al cambiar estado (Home Assistant): {e}")
        return False


def _relay_get_state(config: Dict[str, Any]) -> Optional[bool]:
    status_url = config.get("status_url")
    on_text = config.get("status_on_text")
    if not status_url or not on_text:
        return None
    try:
        response = requests.get(status_url, timeout=HTTP_TIMEOUT)
        response.raise_for_status()
        return on_text in response.text
    except requests.exceptions.RequestException as e:
        logger.debug(f"[{status_url}] No se pudo leer estado (relé HTTP): {e}")
        return None


def _relay_set_state(config: Dict[str, Any], on: bool) -> bool:
    url = config.get("on_url") if on else config.get("off_url")
    if not url:
        return False
    try:
        response = requests.get(url, timeout=HTTP_TIMEOUT)
        return response.ok
    except requests.exceptions.RequestException as e:
        logger.warning(f"[{url}] Fallo al cambiar estado (relé HTTP): {e}")
        return False


# "arduino" habla con una placa ESP32 propia corriendo el firmware de este
# proyecto (firmware/nopal_accessory/nopal_accessory.ino) por USB-serie, para
# quien arma su propio relé/tira LED con una placa de unos pesos en vez de
# comprar un enchufe Tasmota. Cada accesorio registrado controla UN relé de
# la placa (config["relay"], 1-indexado); una misma placa con 4 relés se da
# de alta como 4 accesorios separados que comparten "device"/"location" (ver
# discover_arduino_boards() más abajo para encontrar esos valores). La
# conexión serie se mantiene abierta entre comandos (_arduino_connections)
# para no pagar el margen de arranque de 2s del ESP32 en cada toggle.

_arduino_connections: Dict[str, Any] = {}

# Un lock por puerto físico -- TODO el tráfico serie hacia el mismo device
# (comandos de encendido/apagado y lecturas de estado a través de la
# conexión persistente, y el handshake NOPAL:ID? del descubrimiento) tiene
# que pasar por acá antes de escribir/leer nada. Sin esto, el escaneo de
# descubrimiento (que el frontend dispara en cada refreshAll(), incluido
# justo después de todo power toggle -- ver arduino-accessories.js,
# togglePower()) puede abrir una segunda conexión cruda al mismo puerto
# MIENTRAS la conexión persistente está a mitad de un comando. Confirmado
# contra una placa real durante el debug de este bug: un probeo de
# descubrimiento concurrente (su propio serial.Serial() sobre el mismo
# device) se quedó con una respuesta "ON" que en realidad era la
# contestación pendiente de OTRA consulta de estado en curso por la
# conexión persistente -- dos lectores compitiendo por los mismos bytes que
# llegan de la placa, cada uno se queda con lo que alcanza a leer primero,
# sin ninguna garantía de que sea la respuesta a SU propio comando. Eso deja
# a ambos lados con respuestas cruzadas o truncadas: el que pidió
# "R1:ON" puede no recibir nunca su "OK" (aunque el firmware sí haya
# ejecutado el comando), y viceversa -- exactamente el síntoma reportado
# ("el badge cambia pero el relé no responde" es la cara visible de un
# "OK"/estado que en realidad le llegó a otro lector, o de un comando que le
# llegó al firmware entreverado con el de otro escritor concurrente).
_arduino_locks: Dict[str, threading.Lock] = {}
_arduino_locks_guard = threading.Lock()


def _get_arduino_lock(device: str) -> threading.Lock:
    with _arduino_locks_guard:
        lock = _arduino_locks.get(device)
        if lock is None:
            lock = threading.Lock()
            _arduino_locks[device] = lock
        return lock


def _resolve_arduino_device(config: Dict[str, Any]) -> Optional[str]:
    """Ubicación física primero (estable entre reinicios/replugs, mismo
    criterio que laser_service/marlin_printer_service), 'device' como
    respaldo si no hay ubicación registrada o la placa no está conectada ahí
    ahora mismo."""
    location = config.get("location")
    if location:
        from backend.services.laser_service import _resolve_usb_location
        resolved = _resolve_usb_location(location)
        if resolved:
            return resolved
    return config.get("device")


def _open_arduino_connection(device: str):
    import serial
    ser = _arduino_connections.get(device)
    if ser is not None:
        if ser.is_open:
            return ser
        _arduino_connections.pop(device, None)
    ser = serial.Serial(device, NOPAL_BOARD_BAUD, timeout=1.0)
    # Margen de arranque del ESP32 (toggle de DTR al abrir el puerto) — se
    # paga una sola vez por conexión, no en cada comando.
    time.sleep(2)
    ser.reset_input_buffer()
    _arduino_connections[device] = ser
    return ser


def _arduino_send_command(config: Dict[str, Any], command: str) -> Optional[str]:
    device = _resolve_arduino_device(config)
    if not device:
        return None
    # Todo el intercambio (abrir/reusar la conexión, limpiar el buffer,
    # escribir, leer la respuesta) queda protegido por el lock del puerto --
    # ver _get_arduino_lock. Si se soltara el lock entre pasos, un probeo de
    # descubrimiento concurrente podría colarse justo entre el write() y el
    # readline() y quedarse con la respuesta que le corresponde a este
    # comando.
    with _get_arduino_lock(device):
        try:
            ser = _open_arduino_connection(device)
            ser.reset_input_buffer()
            ser.write(f"{command}\n".encode("utf-8"))
            raw = ser.readline()
        except Exception as e:
            logger.warning(f"[{device}] Fallo al hablar con la placa NOPAL: {e}")
            old = _arduino_connections.pop(device, None)
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            return None
    return raw.decode("utf-8", errors="ignore").strip() or None


def _arduino_http_request(
    config: Dict[str, Any], method: str, path: str, params: Optional[Dict[str, Any]] = None
) -> Optional[str]:
    """Igual que _arduino_send_command pero para accesorios registrados con
    config["transport"] == "wifi" -- pega directo a los endpoints
    /api/relay y /api/led del firmware (mismo protocolo de texto que ya
    habla Serial, ver nopal_accessory.ino: setupWebServer()), protegidos
    con las mismas credenciales OTA que NOPAL ya le pide al usuario al dar
    de alta un accesorio por WiFi (config["ota_username"]/["ota_password"]
    -- no es una credencial nueva). Se devuelve el cuerpo de la respuesta
    tal cual venga (sea "OK" o un "ERR:..."), igual criterio que el
    transporte serie: quien llama decide qué significa la respuesta."""
    ip = config.get("ip")
    if not ip:
        return None
    try:
        # GET va por query string (?n=1, como siempre esperó el firmware).
        # POST va por el cuerpo (form-urlencoded) -- WebServer del ESP32
        # mezcla query+body en server.arg() y por eso nunca se notó, pero
        # ESP8266WebServer (Nopal_FF, NodeMCU) NO lee query string en un
        # POST: devolvía "ERR:UNSUPPORTED" para /api/led aunque las
        # credenciales y el resto de los parámetros fueran correctos.
        request_kwargs = {"params": params} if method.upper() == "GET" else {"data": params}
        response = requests.request(
            method,
            f"http://{ip}{path}",
            auth=(config.get("ota_username", ""), config.get("ota_password", "")),
            timeout=HTTP_TIMEOUT,
            **request_kwargs,
        )
        return response.text.strip() or None
    except requests.exceptions.RequestException as e:
        logger.warning(f"[{ip}] Fallo al hablar con la placa NOPAL por WiFi: {e}")
        return None


def _probe_wifi_battery(ip: str, username: str, password: str) -> Dict[str, Any]:
    """Lee el medidor de batería (MAX17048 por I2C) de una placa NOPAL por
    WiFi. Vive en GET /api/power, no en /api/status, así que hace falta una
    segunda llamada: el firmware solo monta esa ruta cuando el chip
    responde en el bus, y devuelve 404 {"error":"not_found"} en las placas
    que no lo traen cableado. Diccionario vacío en ese caso (y ante
    cualquier fallo de red) -- una placa sin batería no debe mostrar una
    ficha de batería inventada. Timeout corto aparte del HTTP_TIMEOUT
    general porque esto corre en cada refresco de telemetría, encima del
    /api/status que ya se pagó."""
    try:
        response = requests.get(
            f"http://{ip}/api/power",
            auth=(username, password) if username or password else None,
            timeout=BATTERY_HTTP_TIMEOUT,
        )
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        data = response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        logger.debug(f"[{ip}] Sin medidor de bateria: {e}")
        return {}

    if not isinstance(data, dict) or data.get("error"):
        return {}
    # "alerts" y "chip" son objetos anidados en la respuesta del firmware,
    # pero acá no se puede dar por hecho: si la placa sirviera otra cosa en
    # /api/power (un firmware distinto, un proxy, una placa mal
    # identificada), un .get() sobre un string tiraría AttributeError y
    # reventaría probe_wifi_board entero -- la placa se vería como caída
    # por un campo de diagnóstico. Se valida el tipo antes de tocarlos.
    alerts = data.get("alerts")
    if not isinstance(alerts, dict):
        alerts = {}
    chip = data.get("chip")
    if not isinstance(chip, dict):
        chip = {}

    return {
        # "battery_valid" en False (chip presente pero lectura todavía no
        # confiable) SÍ se conserva -- no es None -- para que el frontend
        # sepa que esta placa tiene medidor aunque el dato de este momento
        # no sirva, igual que dht_enabled.
        "battery_valid": data.get("valid"),
        "battery_voltage_v": data.get("voltage_v"),
        "battery_soc_pct": data.get("soc_pct"),
        # Ritmo con signo (%/hora): positivo carga, negativo descarga. Es
        # lo que distingue "hay luz" de "estamos con la batería", sin
        # cablear un sensor de corriente aparte.
        "battery_crate_pct_hr": data.get("crate_pct_hr"),
        "battery_charging": data.get("charging"),
        # El firmware omite este campo cuando el ritmo es demasiado chico
        # para estimar algo con sentido -- acá queda en None y el filtro
        # de optional lo descarta, en vez de mostrar un tiempo inventado.
        "battery_minutes_remaining": data.get("minutes_remaining"),
        # En hibernación el chip mide cada ~45 s en vez de cada 250 ms, así
        # que el dato puede estar viejo aunque la respuesta sea de ahora.
        "battery_hibernating": data.get("hibernating"),
        "battery_alert_soc_pct": data.get("alert_soc_pct"),
        # Banderas del registro STATUS del chip. "reset" es la que importa
        # en un no-break: el firmware la limpia al arrancar, así que verla
        # prendida después significa que el medidor se reinició solo.
        "battery_alert_soc_low": alerts.get("soc_low"),
        "battery_alert_voltage_low": alerts.get("voltage_low"),
        "battery_alert_reset": alerts.get("reset"),
        # Versión/ID de silicio: confirman que el chip es un MAX17048 y no
        # un MAX17043, que usa otro LSB de voltaje y daría lecturas mal
        # escaladas con el mismo código.
        "battery_chip_version": chip.get("version"),
    }


def probe_wifi_board(ip: str, username: str, password: str) -> Optional[Dict[str, Any]]:
    """Prueba una placa NOPAL por WiFi antes de darla de alta: pega a su
    GET /api/status (el mismo endpoint que ya usa el flasheo por OTA) y
    arma la misma forma de capacidades que ya devuelve
    _probe_nopal_board_sync() para placas por USB, así el frontend puede
    reusar el mismo render sin importar el transporte. None si no
    contesta o no es una placa NOPAL real -- nunca se inventa un dato."""
    try:
        response = requests.get(
            f"http://{ip}/api/status",
            auth=(username, password) if username or password else None,
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        logger.debug(f"[{ip}] No se pudo probar la placa NOPAL por WiFi: {e}")
        return None

    if data.get("role") != "accessory":
        return None

    io = data.get("io", {})
    wifi = data.get("wifi", {})
    system = data.get("system", {})
    led = data.get("led", {})
    inputs = data.get("inputs", {})
    relays = data.get("relays", [])
    dht = data.get("dht", {})
    result = {
        "ip": ip,
        "firmware": data.get("firmware", ""),
        "hostname": data.get("hostname") or wifi.get("hostname", ""),
        "relays": io.get("relays", len(relays) if isinstance(relays, list) else 0),
        "pwm_led": bool(io.get("pwm_led")),
        "ws2812": bool(io.get("ws2812") or led.get("type") == "ws2812"),
        "ws2812_count": io.get("ws2812_count", led.get("count", 0)),
        "wifi_connected": bool(wifi.get("connected")),
    }
    optional = {
        "board": data.get("board"),
        "chip": data.get("chip"),
        "protocol": data.get("protocol"),
        "uptime_ms": data.get("uptime_ms", system.get("uptime_ms")),
        "free_heap": data.get("free_heap", system.get("free_heap")),
        "rssi": wifi.get("rssi"),
        "ssid": wifi.get("ssid"),
        "wifi_mode": wifi.get("mode"),
        "a0_raw": inputs.get("a0_raw"),
        "a0_percent": inputs.get("a0_percent"),
        "adc_gpio": inputs.get("adc_gpio"),
        "scene": led.get("scene"),
        "led_effect": led.get("effect"),
        "led_brightness": led.get("brightness"),
        "led_gpio": led.get("gpio"),
        # Firmware sin sensor DHT11 (ESP8266, u otro firmware NOPAL sin
        # este campo) ni siquiera manda "dht" -- dht.get(...) da None acá
        # y el filtro de abajo lo descarta, en vez de mostrar un dato
        # inventado. "dht_enabled" en False (ESP32 sin el sensor
        # habilitado) SÍ se conserva -- no es None -- para que el frontend
        # sepa que el firmware entiende de DHT11 aunque esta placa puntual
        # no lo tenga cableado.
        "dht_enabled": dht.get("enabled"),
        "dht_valid": dht.get("valid"),
        "dht_temp_c": dht.get("t_c"),
        "dht_humidity_pct": dht.get("h_pct"),
        "dht_pin": dht.get("pin"),
        **_probe_wifi_battery(ip, username, password),
    }
    result.update({key: value for key, value in optional.items() if value is not None})
    return result


def release_arduino_connection(device: str) -> None:
    """Cierra y descarta la conexión serie persistente sobre `device` si hay
    una abierta (_arduino_connections). Usado por firmware_flash_service
    antes de invocar esptool: éste necesita control exclusivo del puerto
    para flashear, así que hay que soltarlo antes — y no se debe volver a
    abrir hasta que el flasheo termine (nadie más llama a
    _open_arduino_connection mientras tanto). Toma el mismo lock que
    _arduino_send_command/_probe_nopal_board_sync para no cerrar la conexión
    a mitad de un comando en curso."""
    with _get_arduino_lock(device):
        ser = _arduino_connections.pop(device, None)
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


def _arduino_get_state(config: Dict[str, Any]) -> Optional[bool]:
    if "relay" not in config:
        # Accesorio de tira LED: el firmware no tiene comando de lectura de
        # color (NOPAL:LED?/WS? no existen), así que no hay forma de
        # probear el estado en vivo. Se devuelve el último valor que se
        # confirmó con éxito (persistido en el registro por
        # _persist_led_state), no un dato inventado.
        return config.get("led_on")
    relay = config.get("relay", 1)
    if config.get("transport") == "wifi":
        response = _arduino_http_request(config, "GET", "/api/relay", {"n": relay})
    else:
        response = _arduino_send_command(config, f"NOPAL:R{relay}?")
    if response is None:
        return None
    return {"ON": True, "OFF": False}.get(response)


def _arduino_set_state(config: Dict[str, Any], on: bool) -> bool:
    relay = config.get("relay", 1)
    if config.get("transport") == "wifi":
        response = _arduino_http_request(
            config, "POST", "/api/relay", {"n": relay, "on": "true" if on else "false"}
        )
    else:
        action = "ON" if on else "OFF"
        response = _arduino_send_command(config, f"NOPAL:R{relay}:{action}")
    return response == "OK"


def _arduino_set_led(config: Dict[str, Any], red: int, green: int, blue: int) -> bool:
    """Capacidad adicional del driver "arduino", no parte de la interfaz
    compartida get_state/set_state (que sigue siendo booleana para los
    demás drivers). config["led_mode"] decide si la placa maneja una tira
    PWM analógica ("pwm", comando NOPAL:LED) o WS2812 ("ws2812", comando
    NOPAL:WS) — ver capacidades declaradas por discover_arduino_boards().
    config["transport"] decide, por separado, si el comando viaja por
    serie o por WiFi (ver _arduino_http_request)."""
    is_pwm = config.get("led_mode") == "pwm"
    if config.get("transport") == "wifi":
        response = _arduino_http_request(
            config, "POST", "/api/led",
            {"mode": "pwm" if is_pwm else "ws2812", "r": red, "g": green, "b": blue},
        )
    else:
        prefix = "LED" if is_pwm else "WS"
        response = _arduino_send_command(config, f"NOPAL:{prefix}:{red},{green},{blue}")
    return response == "OK"


DRIVERS: Dict[str, Dict[str, Any]] = {
    "tasmota": {
        "required": ("host",),
        "get_state": _tasmota_get_state,
        "set_state": _tasmota_set_state,
    },
    "home_assistant": {
        # Con la conexión compartida (home_assistant_service) basta el
        # entity_id: base_url y token salen de ahí. Los accesorios viejos que
        # todavía traen base_url/token inline siguen funcionando
        # (_ha_credentials da prioridad a la config inline).
        "required": ("entity_id",),
        "get_state": _ha_get_state,
        "set_state": _ha_set_state,
    },
    "http_relay": {
        "required": ("on_url", "off_url"),
        "get_state": _relay_get_state,
        "set_state": _relay_set_state,
    },
    "arduino": {
        # "relay" no está en required: los accesorios de tira LED
        # (kind="led_strip") no lo llevan, solo "led_mode". Los de relé
        # siempre lo mandan porque el formulario de alta lo exige.
        # "required" es una función acá (no una tupla fija como el resto de
        # los drivers) porque lo que hace falta depende de
        # config["transport"]: "device" para USB, "ip" para WiFi -- ver
        # register_accessory(), que soporta ambas formas.
        "required": lambda config: ("ip",) if config.get("transport") == "wifi" else ("device",),
        "get_state": _arduino_get_state,
        "set_state": _arduino_set_state,
        "set_color": _arduino_set_led,
    },
}


def get_driver_names() -> List[str]:
    return list(DRIVERS.keys())


# ── Descubrimiento de placas Arduino/ESP32 (firmware NOPAL) ──
#
# El driver "arduino" habla con una placa ESP32 que corre
# firmware/nopal_accessory/nopal_accessory.ino por USB-serie. Antes de poder
# controlar nada hay que encontrar en qué puerto está esa placa y qué
# capacidades declaró (cuántos relés, si tiene tira PWM y/o WS2812) — eso es
# lo que hace este bloque, siguiendo el mismo patrón de
# list_usb_laser_ports()/list_usb_marlin_ports() en los otros servicios de
# serie: filtrar por chips USB conocidos, excluir lo ya reclamado por otro
# servicio, y para lo que queda, un handshake liviano que abre y cierra su
# propia conexión.


def _parse_nopal_identification(line: str) -> Optional[Dict[str, Any]]:
    """Parsea la línea que manda sendIdentification() en el firmware, ej.
    'NOPAL,role=accessory,chip=ESP32-D0WD-V3,fw=1.3,relays=4,pwm_led=1,
    ws2812=1,ws2812_count=30,uptime_ms=12345,free_heap=203000,wifi=1,
    wifi_connected=1,wifi_mode=sta,hostname=nopal-accessory,ip=192.168.1.50,
    ota=1,ota_path=/update'. None si la línea no viene de una placa NOPAL
    (puede ser ruido de arranque, u otro firmware que no es el nuestro).
    Todos los campos agregados después de la 1.0 (uptime_ms/free_heap desde
    1.2, wifi*/hostname/ip/ota* desde 1.3) son opcionales con default
    seguro — una placa con firmware viejo simplemente no los manda y no
    debe romper el parseo. El frontend debe tratar uptime_ms/free_heap en 0
    como "no reportado", no como un valor real."""
    if not line.startswith("NOPAL,"):
        return None
    fields: Dict[str, str] = {}
    for part in line.split(",")[1:]:
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        fields[key] = value
    if fields.get("role") != "accessory":
        return None
    try:
        return {
            "board": fields.get("board", ""),
            "chip": fields.get("chip", ""),
            "firmware": fields.get("fw", ""),
            "protocol": int(fields.get("protocol", 0)),
            "relays": int(fields.get("relays", 0)),
            "pwm_led": fields.get("pwm_led") == "1",
            "ws2812": fields.get("ws2812") == "1",
            "ws2812_count": int(fields.get("ws2812_count", 0)),
            "uptime_ms": int(fields.get("uptime_ms", 0)),
            "free_heap": int(fields.get("free_heap", 0)),
            "wifi": fields.get("wifi") == "1",
            "wifi_connected": fields.get("wifi_connected") == "1",
            "wifi_mode": fields.get("wifi_mode", ""),
            "hostname": fields.get("hostname", ""),
            "ip": fields.get("ip", ""),
            "ota": fields.get("ota") == "1",
            "ota_path": fields.get("ota_path", ""),
            "rssi": int(fields.get("rssi", 0)),
            "analog_inputs": int(fields.get("analog_inputs", 0)),
            "adc_gpio": int(fields.get("adc_pin", 0)),
            "a0_raw": int(fields.get("a0_raw", 0)),
            "scene": fields.get("scene", ""),
        }
    except ValueError:
        return None


def _read_nopal_identification(ser, timeout: float) -> Optional[Dict[str, Any]]:
    """Manda NOPAL:ID? por una conexión ya abierta (persistente o recién
    creada) y espera la línea de identificación hasta `timeout`. Extraído de
    _probe_nopal_board_sync para poder reusarlo tanto sobre una conexión
    persistente como sobre una temporal (ver ahí el porqué)."""
    try:
        ser.reset_input_buffer()
        request_sent_at = time.monotonic()
        ser.write(b"NOPAL:ID?\n")
    except Exception:
        return None
    end_time = time.monotonic() + timeout
    while time.monotonic() < end_time:
        try:
            raw = ser.readline()
        except Exception:
            return None
        if not raw:
            continue
        parsed = _parse_nopal_identification(raw.decode("utf-8", errors="ignore").strip())
        if parsed:
            parsed["latency_ms"] = round((time.monotonic() - request_sent_at) * 1000)
            return parsed
    return None


def _probe_nopal_board_sync(device: str, baud: int = NOPAL_BOARD_BAUD, timeout: float = 2.5) -> Optional[Dict[str, Any]]:
    """Handshake NOPAL:ID? contra `device`, protegido por el mismo lock por
    puerto que usa _arduino_send_command (ver _get_arduino_lock) -- este
    probeo se dispara en cada refreshAll() del frontend, incluido justo
    después de todo power toggle, así que NO puede competir por los mismos
    bytes con un comando en curso por la conexión persistente.

    Si ya hay una conexión persistente abierta sobre este puerto
    (_arduino_connections, ej. porque ya hay un accesorio registrado ahí),
    se reutiliza esa misma conexión en vez de abrir una segunda: evita pagar
    de nuevo el margen de arranque de 2s (la placa ya está lista hace rato)
    y, sobre todo, evita que dos objetos serial.Serial() distintos lean del
    mismo puerto físico a la vez -- confirmado contra hardware real durante
    el debug de este bug: dos lectores concurrentes sobre el mismo /dev
    terminan robándose respuestas entre sí (uno se queda con la
    contestación que en realidad esperaba el otro), dejando ambos lados con
    datos cruzados o comandos que nunca llegan a confirmarse aunque la
    placa sí los haya ejecutado.

    Si no hay conexión persistente todavía (primer probeo antes de
    registrar el accesorio), se abre una temporal con el margen de arranque
    de siempre, se usa y se cierra -- igual que antes, pero ahora bajo el
    lock del puerto para que nadie más pueda abrir otra en simultáneo."""
    with _get_arduino_lock(device):
        existing = _arduino_connections.get(device)
        if existing is not None:
            if not existing.is_open:
                _arduino_connections.pop(device, None)
                existing = None
        if existing is not None:
            try:
                return _read_nopal_identification(existing, timeout)
            except Exception as e:
                logger.warning(f"[{device}] Fallo al probear por la conexión persistente: {e}")
                old = _arduino_connections.pop(device, None)
                if old is not None:
                    try:
                        old.close()
                    except Exception:
                        pass
                # Sigue abajo e intenta con una conexión temporal nueva.

        try:
            import serial
        except ImportError:
            return None
        try:
            ser = serial.Serial(device, baud, timeout=0.5)
        except Exception:
            return None
        try:
            # El ESP32 resetea al abrir el puerto (toggle de DTR vía
            # CH340/CP2102 o el USB nativo) — mismo margen de arranque que
            # laser_service.py antes de mandar el primer comando, si no el
            # ID? se pierde. Solo aplica acá, en la rama sin conexión
            # persistente todavía: si ya existe una, la placa hace rato que
            # está arrancada y este sleep se salta.
            time.sleep(2)
            return _read_nopal_identification(ser, timeout)
        finally:
            try:
                ser.close()
            except Exception:
                pass


def list_usb_arduino_ports() -> List[Dict[str, Any]]:
    """Puertos USB candidatos para una placa de accesorios NOPAL: misma
    whitelist de chips que láser/CNC/Marlin (CH340, CP2102, ESP32), excluyendo
    lo ya reclamado por Klipper o ya registrado como láser/CNC o impresora
    Marlin, para que el mismo puerto físico no se ofrezca en varios flujos de
    alta a la vez (mismo criterio que list_usb_marlin_ports)."""
    from backend.services.laser_service import get_registered_lasers, list_usb_laser_ports
    from backend.services.marlin_printer_service import get_registered_printers

    laser_entries = [e for e in get_registered_lasers() if e.get("host", "").startswith("usb:")]
    claimed_laser_locations = {e["location"] for e in laser_entries if e.get("location")}
    claimed_laser_devices = {e["host"][len("usb:"):] for e in laser_entries if not e.get("location")}

    printer_entries = get_registered_printers()
    claimed_printer_locations = {e["location"] for e in printer_entries if e.get("location")}
    claimed_printer_devices = {
        e.get("device") for e in printer_entries if not e.get("location") and e.get("device")
    }

    claimed_locations = claimed_laser_locations | claimed_printer_locations
    claimed_devices = claimed_laser_devices | claimed_printer_devices

    return [
        port for port in list_usb_laser_ports()
        if port["device"] not in claimed_devices
        and not (port.get("location") and port["location"] in claimed_locations)
    ]


def _discover_arduino_boards_sync() -> List[Dict[str, Any]]:
    boards = []
    for port in list_usb_arduino_ports():
        identification = _probe_nopal_board_sync(port["device"])
        if identification is not None:
            boards.append({**port, **identification})
    return boards


async def discover_arduino_boards() -> List[Dict[str, Any]]:
    """Escanea los puertos USB candidatos y hace el handshake NOPAL:ID? en
    cada uno, en un hilo aparte (abrir puertos serie y esperar el margen de
    arranque de la placa no debe bloquear el event loop de FastAPI). Devuelve
    solo los que efectivamente contestaron como firmware NOPAL: el puerto que
    tomaron y el modelo/capacidades que declararon."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _discover_arduino_boards_sync)


def _probe_configured_board_sync(board: Dict[str, Any]) -> Dict[str, Any]:
    """Lee telemetría de una placa persistida sin inventar valores.

    Por USB reutiliza el handshake NOPAL protegido por lock. Por WiFi usa
    /api/status, que el firmware deja público porque es de solo lectura.
    """
    info: Optional[Dict[str, Any]] = None
    transport = ""
    if board.get("device"):
        transport = "usb"
        info = _probe_nopal_board_sync(str(board["device"]), timeout=1.5)
    elif board.get("ip"):
        transport = "wifi"
        info = probe_wifi_board(str(board["ip"]), "", "")
    return {
        "id": board.get("id"),
        "name": board.get("name"),
        "catalog_id": board.get("catalog_id"),
        "transport": transport or None,
        "online": info is not None,
        "telemetry": info or {},
    }


async def get_configured_boards_telemetry(boards: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    loop = asyncio.get_event_loop()
    tasks = [loop.run_in_executor(None, _probe_configured_board_sync, board) for board in boards]
    return await asyncio.gather(*tasks) if tasks else []


async def get_ambient_temperature_c() -> Optional[float]:
    """Temperatura ambiente del taller, tomada del DHT11 de la placa que el
    usuario eligió como sensor ambiente (ver
    board_pinmap_service.set_ambient_sensor_board) -- llamada por
    dashboard_service.py del core, que la deja en None si no hay ninguna
    placa elegida, si no responde, o si su lectura de DHT11 todavía no es
    válida. Nunca inventa un dato: sin selección real, no hay ficha."""
    board_id = board_pinmap_service.get_ambient_sensor_board_id()
    if board_id is None:
        return None

    board = next((b for b in board_pinmap_service.list_boards() if b.get("id") == board_id), None)
    if board is None:
        return None

    loop = asyncio.get_event_loop()
    probed = await loop.run_in_executor(None, _probe_configured_board_sync, board)
    telemetry = probed.get("telemetry") or {}
    if not telemetry.get("dht_valid"):
        return None
    return telemetry.get("dht_temp_c")


# ── Registro de accesorios (persistido) ──

def _load_registry() -> List[Dict[str, Any]]:
    try:
        with open(REGISTRY_PATH, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return []


def _save_registry(entries: List[Dict[str, Any]]):
    try:
        with open(REGISTRY_PATH, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=2)
    except OSError:
        pass


def _public(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Oculta credenciales (ej. token de Home Assistant, contraseña OTA de
    un accesorio arduino por WiFi) antes de devolver la entrada — no hay
    razón para que vuelvan en cada GET del listado."""
    config = dict(entry.get("config", {}))
    if "token" in config:
        config["token"] = "***"
    if "ota_password" in config:
        config["ota_password"] = "***"
    return {**entry, "config": config}


def get_accessories() -> List[Dict[str, Any]]:
    return [_public(e) for e in _load_registry()]


# Cómo se reconoce al accesorio que extrae el humo. El registro no tiene un
# campo de "rol" y agregarlo pediría UI nueva, así que se identifica por
# nombre -- que es lo único que el usuario ya controla desde el panel.
# Consecuencia a tener presente: si el accesorio se renombra a algo que no
# contenga esta palabra, el aviso deja de emitirse en silencio.
EXTRACTION_NAME_HINT = "extractor"


def get_extraction_accessories(status: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Filtra los accesorios de extracción de una lista YA obtenida con
    get_accessories_status(). Recibe la lista en vez de pedirla de nuevo a
    propósito: get_accessories_status() consulta por HTTP a cada placa, y el
    único llamador (las notificaciones del core) ya la tiene en la mano --
    volver a pedirla duplicaría ese costo en cada consulta del badge.

    Qué accesorio es el extractor es una decisión de hardware, y el hardware
    es del plugin: el core sabe si un láser está trabajando, pero no debe
    saber que "Extractor" vive en un relé de la .84. Mismo reparto que
    machine_led_automation."""
    hint = EXTRACTION_NAME_HINT
    return [a for a in status if hint in (a.get("name") or "").lower()]


def get_accessory_connection(accessory_id: str) -> Optional[Dict[str, Any]]:
    """Config de conexión SIN redactar (ip/device/credenciales OTA reales)
    de un accesorio -- solo para uso interno del servidor (ej. flashear
    firmware por OTA sin pedirle la contraseña de nuevo al usuario). Nunca
    se expone tal cual por una respuesta de API pública -- ver _public(),
    que sí redacta ota_password para /api/accessories."""
    entry = next((e for e in _load_registry() if e.get("id") == accessory_id), None)
    return entry.get("config") if entry else None


def register_accessory(name: str, kind: str, driver: str, config: Dict[str, Any]) -> Dict[str, Any]:
    spec = DRIVERS.get(driver)
    if spec is None:
        raise ValueError(f"Driver desconocido: {driver}")

    required = spec["required"](config) if callable(spec["required"]) else spec["required"]
    missing = [key for key in required if not config.get(key)]
    if missing:
        raise ValueError(f"Faltan campos de configuración: {', '.join(missing)}")

    entries = _load_registry()
    entry = {
        "id": uuid.uuid4().hex[:12],
        "name": name,
        "kind": kind or "other",
        "driver": driver,
        "config": config,
        "registered_at": time.time(),
    }
    entries.append(entry)
    _save_registry(entries)
    logger.info(f"Accesorio registrado: {name} ({driver}, {entry['kind']})")
    log_event(entry["id"], entry["name"], "registered", {"kind": entry["kind"], "driver": driver})
    return _public(entry)


def register_home_assistant_entities(entries: List[Dict[str, Any]]) -> tuple:
    """Registra varias entidades de Home Assistant de una sola vez.

    Cada una se da de alta como accesorio ``driver="home_assistant"`` con solo
    el ``entity_id`` (base_url/token salen de la conexión compartida). Devuelve
    ``(creados, omitidos)``: ``creados`` son los accesorios nuevos y
    ``omitidos`` los ``entity_id`` que ya estaban registrados, para no duplicar
    un accesorio si el usuario vuelve a elegir la misma entidad.
    """
    existing = {
        (e.get("config") or {}).get("entity_id")
        for e in _load_registry()
        if e.get("driver") == "home_assistant"
    }
    created: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        entity_id = (item.get("entity_id") or "").strip()
        if not entity_id:
            continue
        if entity_id in existing:
            skipped.append(entity_id)
            continue
        name = (item.get("name") or "").strip() or entity_id
        created.append(register_accessory(name, "other", "home_assistant", {"entity_id": entity_id}))
        existing.add(entity_id)
    return created, skipped


def unregister_accessory(accessory_id: str) -> bool:
    entries = _load_registry()
    removed = next((e for e in entries if e.get("id") == accessory_id), None)
    filtered = [e for e in entries if e.get("id") != accessory_id]
    changed = len(filtered) != len(entries)
    if changed:
        _save_registry(filtered)
        logger.info(f"Accesorio eliminado: {accessory_id}")
        log_event(accessory_id, removed["name"] if removed else accessory_id, "removed")
    return changed


def rename_accessory(accessory_id: str, name: str) -> Optional[Dict[str, Any]]:
    entries = _load_registry()
    entry = next((e for e in entries if e.get("id") == accessory_id), None)
    if entry is None:
        return None
    old_name = entry["name"]
    entry["name"] = name
    _save_registry(entries)
    log_event(entry["id"], name, "renamed", {"from": old_name})
    return _public(entry)


def _get_accessories_status_sync() -> List[Dict[str, Any]]:
    result = []
    for entry in _load_registry():
        spec = DRIVERS.get(entry["driver"])
        state = spec["get_state"](entry["config"]) if spec else None
        result.append({**_public(entry), "on": state})
    return result


async def get_accessories_status() -> List[Dict[str, Any]]:
    """Versión async (en un hilo aparte) — mismo criterio que el probeo de
    red del registro de láseres: no bloquear el event loop de FastAPI
    mientras se esperan los timeouts HTTP de cada accesorio."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _get_accessories_status_sync)


async def set_accessory_power(accessory_id: str, on: bool) -> Optional[bool]:
    """None si el accesorio no existe en el registro; True/False según si el
    driver logró (o no) cambiar el estado."""
    entry = next((e for e in _load_registry() if e.get("id") == accessory_id), None)
    if entry is None:
        return None

    spec = DRIVERS.get(entry["driver"])
    if spec is None:
        return False

    loop = asyncio.get_event_loop()
    ok = await loop.run_in_executor(None, spec["set_state"], entry["config"], on)
    if ok:
        log_event(entry["id"], entry["name"], "power_on" if on else "power_off")
    return ok


async def set_accessory_led_color(accessory_id: str, red: int, green: int, blue: int) -> Optional[bool]:
    """None si el accesorio no existe o su driver no soporta color
    ("set_color"); True/False según si la placa confirmó el cambio. A
    diferencia de set_accessory_power, aquí SÍ se persiste el resultado en
    accessory_registry.json (led_color/led_on) porque el firmware no tiene
    forma de contestar "qué color tengo ahora" — sin esto, _arduino_get_state
    no tendría de dónde sacar un estado no inventado para tiras LED."""
    entries = _load_registry()
    entry = next((e for e in entries if e.get("id") == accessory_id), None)
    if entry is None:
        return None

    spec = DRIVERS.get(entry["driver"])
    set_color = spec.get("set_color") if spec else None
    if set_color is None:
        return None

    loop = asyncio.get_event_loop()
    ok = await loop.run_in_executor(None, set_color, entry["config"], red, green, blue)
    if ok:
        entry["config"]["led_color"] = [red, green, blue]
        entry["config"]["led_on"] = any((red, green, blue))
        _save_registry(entries)
        log_event(entry["id"], entry["name"], "led_color", {"color": [red, green, blue]})
    return ok


def _refresh_stored_protocol(accessory_id: str, config: Dict[str, Any]) -> int:
    """Sondea la placa y persiste su protocolo si resultó ser mayor que el
    guardado.

    El protocolo del registro es el del momento del ALTA. Tras flashear, una
    placa puede saber hacer cosas nuevas mientras el registro sigue diciendo
    que no, y el efecto es de los peores: todo contesta OK y nada pasa.
    get_led_targets() ya refrescaba este dato en vivo, pero solo para
    pintarlo en el configurador -- quien decide si se puede animar lee el
    guardado, así que la mejora no llegaba nunca.

    Se comprueba UNA vez, cuando el guardado se queda corto; en cuanto se
    persiste, deja de costar sondeos.
    """
    ip = str(config.get("ip") or "")
    if not ip:
        return int(config.get("protocol") or 0)
    live = probe_wifi_board(ip, "", "")
    live_protocol = int((live or {}).get("protocol") or 0)
    if live_protocol <= int(config.get("protocol") or 0):
        return int(config.get("protocol") or 0)

    entries = _load_registry()
    for entry in entries:
        if entry.get("id") == accessory_id:
            entry.setdefault("config", {})["protocol"] = live_protocol
            entry["config"]["segment_capable"] = bool(
                entry["config"].get("segment_capable") or live_protocol >= 4
            )
            break
    _save_registry(entries)
    config["protocol"] = live_protocol
    return live_protocol


async def set_accessory_led_effect(
    accessory_id: str, effect: str, start: int, count: int, **params: Any
) -> Optional[bool]:
    """Arranca un efecto animado en una ventana de la tira, o lo detiene con
    ``effect="off"``.

    La diferencia de fondo con set_accessory_led_segment: aquí NO se manda un
    color por fotograma. Se manda la intención UNA vez y la placa la renderiza
    sola (ver serviceLeds() en el firmware), así que una animación no cuesta
    tráfico mientras dura. Animar desde acá exigiría una petición por
    fotograma, que es justo lo que hacía imposible tener animaciones.

    Devuelve None -- no False -- cuando el accesorio no puede animar, para que
    quien llame distinga "no soportado" (y caiga al camino de color plano) de
    "lo intenté y falló". Requiere protocolo 5: el firmware 4 ignora el
    parámetro y contesta OK pintando un color fijo, o sea que sin esta
    comprobación la animación fallaría en silencio.

    Solo por WiFi: el camino serie no tiene comando de efecto todavía.
    """
    entry = next((e for e in _load_registry() if e.get("id") == accessory_id), None)
    if entry is None or entry.get("driver") != "arduino":
        return None
    config = entry.get("config") or {}
    if config.get("led_mode") != "ws2812" or config.get("transport") != "wifi":
        return None
    if int(config.get("protocol") or 0) < 5:
        loop = asyncio.get_event_loop()
        refreshed = await loop.run_in_executor(
            None, lambda: _refresh_stored_protocol(accessory_id, config)
        )
        if refreshed < 5:
            return None

    payload: Dict[str, Any] = {
        "mode": "ws2812",
        "effect": effect,
        "start": int(start),
        "count": int(count),
    }
    payload.update({k: int(v) for k, v in params.items() if v is not None})

    loop = asyncio.get_event_loop()
    response = await loop.run_in_executor(
        None, lambda: _arduino_http_request(config, "POST", "/api/led", payload)
    )
    return response == "OK"


async def set_accessory_led_segment(
    accessory_id: str, start: int, count: int, red: int, green: int, blue: int
) -> Optional[bool]:
    """Cambia una porción de una tira sin fingir soporte en firmware viejo.

    Protocolo 3 solo entiende color para la tira completa. Protocolo 4 agrega
    ``start``/``count`` en WiFi y ``NOPAL:WSSEG`` por serie. Si la selección
    abarca toda la tira reutilizamos el comando histórico, compatible con
    ambas versiones.
    """
    entries = _load_registry()
    entry = next((item for item in entries if item.get("id") == accessory_id), None)
    if entry is None:
        return None
    config = entry.get("config") or {}
    if entry.get("driver") != "arduino" or not config.get("led_mode"):
        return None

    start, count = int(start), int(count)
    led_count = int(config.get("led_count") or config.get("ws2812_count") or 0)
    if start < 0 or count < 1 or (led_count and start + count > led_count):
        return False
    whole_strip = start == 0 and (not led_count or count >= led_count)
    if whole_strip:
        return await set_accessory_led_color(accessory_id, red, green, blue)

    protocol = int(config.get("protocol") or 0)
    if not (config.get("segment_capable") or protocol >= 4):
        return False
    if config.get("led_mode") != "ws2812":
        return False

    if config.get("transport") == "wifi":
        response = await asyncio.get_event_loop().run_in_executor(
            None,
            _arduino_http_request,
            config,
            "POST",
            "/api/led",
            {"mode": "ws2812", "start": start, "count": count, "r": red, "g": green, "b": blue},
        )
    else:
        command = f"NOPAL:WSSEG:{start},{count},{red},{green},{blue}"
        response = await asyncio.get_event_loop().run_in_executor(None, _arduino_send_command, config, command)
    ok = response == "OK"
    if ok:
        segments = dict(config.get("led_segments") or {})
        segments[f"{start}:{count}"] = [red, green, blue]
        config["led_segments"] = segments
        entry["config"] = config
        _save_registry(entries)
        log_event(entry["id"], entry["name"], "led_segment", {
            "start": start, "count": count, "color": [red, green, blue]
        })
    return ok
