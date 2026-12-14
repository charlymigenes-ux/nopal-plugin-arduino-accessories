import json

import requests as requests_lib

from .conftest import accessory_service, home_assistant_service


CONNECTION = {"base_url": "http://ha.local:8123", "token": "super-token"}


def _save_connection(client, as_admin, base_url=None, token=None):
    return client.post(
        "/api/accessories/home-assistant/connection",
        data={
            "base_url": CONNECTION["base_url"] if base_url is None else base_url,
            "token": CONNECTION["token"] if token is None else token,
        },
    )


class FakeResponse:
    def __init__(self, payload=None, ok=True, status_code=200):
        self._payload = payload
        self.ok = ok
        self.status_code = status_code

    def raise_for_status(self):
        if not (200 <= self.status_code < 300):
            raise requests_lib.exceptions.HTTPError(f"{self.status_code}")

    def json(self):
        return self._payload


def _ha_states_payload():
    return [
        {"entity_id": "switch.enchufe_1", "state": "off",
         "attributes": {"friendly_name": "Enchufe 1"}},
        {"entity_id": "switch.enchufe_2", "state": "on",
         "attributes": {"friendly_name": "Enchufe 2"}},
        {"entity_id": "light.led_taller", "state": "on",
         "attributes": {"friendly_name": "LED taller"}},
        # De solo lectura: no debe aparecer en el listado.
        {"entity_id": "sensor.temperatura", "state": "23.4",
         "attributes": {"friendly_name": "Temperatura"}},
    ]


class TestHaConnection:
    def test_not_configured_by_default(self, client, as_admin):
        response = client.get("/api/accessories/home-assistant/connection")
        assert response.status_code == 200
        assert response.json() == {"configured": False, "base_url": ""}

    def test_save_then_get_redacts_token(self, client, as_admin):
        assert _save_connection(client, as_admin).status_code == 200
        response = client.get("/api/accessories/home-assistant/connection")
        assert response.status_code == 200
        body = response.json()
        assert body["configured"] is True
        assert body["base_url"] == CONNECTION["base_url"]
        assert "token" not in body

    def test_save_requires_token(self, client, as_admin):
        response = _save_connection(client, as_admin, token="")
        assert response.status_code == 400

    def test_delete_clears(self, client, as_admin):
        _save_connection(client, as_admin)
        response = client.delete("/api/accessories/home-assistant/connection")
        assert response.status_code == 200
        assert response.json() == {"configured": False, "base_url": ""}

    def test_requires_admin(self, client, as_operator):
        assert client.get("/api/accessories/home-assistant/connection").status_code == 403
        assert _save_connection(client, as_operator).status_code == 403
        assert client.delete("/api/accessories/home-assistant/connection").status_code == 403


class TestHaEntities:
    def test_lists_only_controllable_entities(self, client, as_admin, monkeypatch):
        _save_connection(client, as_admin)
        monkeypatch.setattr(
            home_assistant_service.requests, "get",
            lambda url, headers=None, timeout=None: FakeResponse(_ha_states_payload()),
        )
        response = client.get("/api/accessories/home-assistant/entities")
        assert response.status_code == 200
        entities = response.json()["entities"]
        assert [e["entity_id"] for e in entities] == [
            "light.led_taller", "switch.enchufe_1", "switch.enchufe_2",
        ]  # ordenadas por dominio y nombre; el sensor queda fuera

    def test_requires_connection_first(self, client, as_admin):
        response = client.get("/api/accessories/home-assistant/entities")
        assert response.status_code == 400

    def test_unreachable_returns_502(self, client, as_admin, monkeypatch):
        _save_connection(client, as_admin)
        def _boom(url, headers=None, timeout=None):
            raise requests_lib.exceptions.ConnectionError("refused")
        monkeypatch.setattr(home_assistant_service.requests, "get", _boom)
        response = client.get("/api/accessories/home-assistant/entities")
        assert response.status_code == 502

    def test_requires_admin(self, client, as_operator):
        assert client.get("/api/accessories/home-assistant/entities").status_code == 403


class TestHaBulkRegister:
    def test_registers_all_and_skips_duplicates(self, client, as_admin):
        entries = json.dumps([
            {"entity_id": "switch.enchufe_1", "name": "Enchufe 1"},
            {"entity_id": "switch.enchufe_2", "name": "Enchufe 2"},
        ])
        first = client.post("/api/accessories/home-assistant/bulk", data={"entries": entries})
        assert first.status_code == 200
        assert len(first.json()["created"]) == 2
        assert first.json()["skipped"] == []

        # Repetir solo uno: se omite, no se duplica.
        second = client.post(
            "/api/accessories/home-assistant/bulk",
            data={"entries": json.dumps([{"entity_id": "switch.enchufe_1"}])},
        )
        assert second.status_code == 200
        assert second.json()["created"] == []
        assert second.json()["skipped"] == ["switch.enchufe_1"]

        listing = client.get("/api/accessories").json()["accessories"]
        assert len(listing) == 2
        assert all(e["driver"] == "home_assistant" for e in listing)
        assert {e["config"]["entity_id"] for e in listing} == {
            "switch.enchufe_1", "switch.enchufe_2",
        }
        # El token de la conexión compartida no se filtra en el config.
        assert all("token" not in e["config"] for e in listing)

    def test_invalid_json_rejected(self, client, as_admin):
        response = client.post("/api/accessories/home-assistant/bulk", data={"entries": "no-json"})
        assert response.status_code == 400

    def test_requires_admin(self, client, as_operator):
        response = client.post(
            "/api/accessories/home-assistant/bulk", data={"entries": "[]"},
        )
        assert response.status_code == 403


class TestHaStateBackwardCompat:
    def test_inline_credentials_still_win(self, client, as_admin, monkeypatch):
        """Un accesorio viejo con base_url/token inline los usa tal cual."""
        entry = client.post(
            "/api/accessories",
            data={
                "name": "Viejo",
                "kind": "other",
                "driver": "home_assistant",
                "config": json.dumps({
                    "base_url": "http://viejo.local:8123",
                    "token": "token-viejo",
                    "entity_id": "switch.viejo",
                }),
            },
        ).json()
        seen = {}
        def fake_post(url, headers=None, json=None, timeout=None):
            seen["url"] = url
            seen["auth"] = headers.get("Authorization")
            return FakeResponse()
        monkeypatch.setattr(accessory_service.requests, "post", fake_post)

        assert accessory_service._ha_set_state(
            {"base_url": "http://viejo.local:8123", "token": "token-viejo", "entity_id": "switch.viejo"},
            True,
        ) is True
        assert seen["url"] == "http://viejo.local:8123/api/services/switch/turn_on"
        assert seen["auth"] == "Bearer token-viejo"

    def test_shared_connection_used_when_inline_missing(self, client, as_admin, monkeypatch):
        _save_connection(client, as_admin)
        seen = {}
        def fake_post(url, headers=None, json=None, timeout=None):
            seen["url"] = url
            seen["auth"] = headers.get("Authorization")
            return FakeResponse()
        monkeypatch.setattr(accessory_service.requests, "post", fake_post)

        assert accessory_service._ha_set_state(
            {"entity_id": "switch.enchufe_1"}, False,
        ) is True
        assert seen["url"] == f"{CONNECTION['base_url']}/api/services/switch/turn_off"
        assert seen["auth"] == f"Bearer {CONNECTION['token']}"

    def test_without_any_connection_returns_false(self, client, as_admin):
        assert accessory_service._ha_set_state({"entity_id": "switch.x"}, True) is False
        assert accessory_service._ha_get_state({"entity_id": "switch.x"}) is None
