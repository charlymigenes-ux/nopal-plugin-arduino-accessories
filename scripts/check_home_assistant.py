#!/usr/bin/env python3
"""Diagnóstico de la integración Home Assistant (plugin arduino-accessories).

Dos modos, sin tocar la configuración real de NOPAL (usa archivos temporales):

- **Diagnóstico real**: apuntás a tu Home Assistant y comprueba conexión,
  lista las entidades controlables (tus enchufes/relés/luces) y, con
  ``--toggle``, prueba un encendido/apagado de una entidad.

      HA_URL=http://192.168.1.50:8123 HA_TOKEN=xxxx python scripts/check_home_assistant.py
      HA_URL=... HA_TOKEN=... python scripts/check_home_assistant.py --toggle switch.enchufe_1

- **Self-test**: sin un HA real (levanta uno simulado y corre el flujo
  completo por HTTP de verdad). Sirve para CI o para verificar el código.

      python scripts/check_home_assistant.py --self-test
"""

import argparse
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

from backend.services import home_assistant_service as ha


def list_entities_print():
    try:
        entities = ha.list_entities()
    except ValueError as exc:
        print(f"ERROR al listar entidades: {exc}")
        return None
    print(f"Entidades controlables encontradas: {len(entities)}")
    for entity in entities:
        print(f"  - {entity['entity_id']:<28} {entity['name']:<20} ({entity['state']})")
    return entities


def diagnostic(url: str, token: str, toggle: str) -> int:
    # Archivos temporales: el diagnóstico no pisa la conexión guardada real.
    ha.CONNECTION_PATH = Path(tempfile.gettempdir()) / "ha_check_connection.json"

    ha.save_connection(url, token)
    pub = ha.public_connection()
    print(f"Conexión: {pub['base_url']} (token {'guardado' if pub['configured'] else 'FALTA'})")

    if list_entities_print() is None:
        return 1

    if toggle:
        from backend.services import accessory_service as acc
        acc.REGISTRY_PATH = str(Path(tempfile.gettempdir()) / "ha_check_registry.json")
        print(f"\nProbando encendido/apagado de «{toggle}»…")
        on_ok = acc._ha_set_state({"entity_id": toggle}, True)
        off_ok = acc._ha_set_state({"entity_id": toggle}, False)
        print(f"  turn_on:  {'OK' if on_ok else 'FALLÓ'}")
        print(f"  turn_off: {'OK' if off_ok else 'FALLÓ'}")
    return 0


# ── self-test: Home Assistant simulado (mismo protocolo REST) ──

_SWITCHES = {
    "switch.enchufe_1": "off",
    "switch.enchufe_2": "on",
    "switch.enchufe_3": "off",
    "switch.enchufe_4": "on",
}
_ENTITIES = [
    {"entity_id": k, "state": v, "attributes": {"friendly_name": f"Enchufe {k[-1]}"}}
    for k, v in _SWITCHES.items()
] + [{"entity_id": "sensor.temperatura", "state": "23.4", "attributes": {"friendly_name": "Temperatura"}}]


class _MockHA(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/states":
            self._send(200, _ENTITIES)
        elif self.path.startswith("/api/states/"):
            entity_id = self.path[len("/api/states/"):]
            match = next((e for e in _ENTITIES if e["entity_id"] == entity_id), None)
            self._send(200, match) if match else self._send(404, {"message": "Entity not found"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        entity_id = body.get("entity_id")
        if self.path.endswith("/turn_on"):
            _SWITCHES[entity_id] = "on"
        elif self.path.endswith("/turn_off"):
            _SWITCHES[entity_id] = "off"
        self._send(200, [])


def self_test() -> int:
    server = HTTPServer(("127.0.0.1", 0), _MockHA)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    ha.CONNECTION_PATH = Path(tempfile.gettempdir()) / "ha_check_connection.json"

    print(f"Self-test contra Home Assistant simulado en {base_url}\n")
    ha.save_connection(base_url, "token-self-test")
    pub = ha.public_connection()
    assert pub == {"configured": True, "base_url": base_url}, pub
    print("Conexión guardada y token redactado: OK")

    entities = list_entities_print()
    assert entities is not None and len(entities) == 4, "se esperaban 4 switches"
    assert all(e["entity_id"].startswith("switch.") for e in entities), "el sensor no debe aparecer"

    from backend.services import accessory_service as acc
    acc.REGISTRY_PATH = str(Path(tempfile.gettempdir()) / "ha_check_registry.json")
    assert acc._ha_set_state({"entity_id": "switch.enchufe_1"}, True) is True
    assert acc._ha_set_state({"entity_id": "switch.enchufe_1"}, False) is True
    assert acc._ha_get_state({"entity_id": "switch.enchufe_1"}) is False
    print("\nEncendido/apagado y lectura de estado: OK")

    server.shutdown()
    print("\n✅ Self-test: TODO OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Diagnóstico de la integración Home Assistant")
    parser.add_argument("--url", help="URL base de Home Assistant (ej. http://192.168.1.50:8123)")
    parser.add_argument("--token", help="Token de larga duración de Home Assistant")
    parser.add_argument("--toggle", help="entity_id para probar encendido/apagado")
    parser.add_argument("--self-test", action="store_true", help="Corre contra un HA simulado (sin red)")
    args = parser.parse_args()

    if args.self_test:
        return self_test()

    url = args.url or os.environ.get("HA_URL")
    token = args.token or os.environ.get("HA_TOKEN")
    if not url or not token:
        parser.error("Faltan --url y --token (o HA_URL/HA_TOKEN). Probá --self-test sin un HA real.")
    return diagnostic(url, token, args.toggle)


if __name__ == "__main__":
    sys.exit(main())
