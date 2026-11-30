from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import chains_api, deps
from api.middleware import AuthMiddleware
from core.security import TokenPayload


def client_as(monkeypatch, role):
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(chains_api.fin_router)
    monkeypatch.setattr(deps, "active_role", lambda uid: {"username": "Sample", "role": role})
    monkeypatch.setattr(deps, "decode_token", lambda _: TokenPayload(7, "Sample", "user", 0))
    saved = []
    monkeypatch.setattr(
        "skills.beta_alpha.forge.save_chain_yaml",
        lambda text, source: (saved.append(text) or True, [], "/srv/skills/beta_alpha/chains/x.yaml"),
    )
    return TestClient(app), saved


def test_saving_a_shared_seed_chain_is_an_administrator_action(monkeypatch):
    headers = {"Authorization": "Bearer test-session"}
    body = {"yaml": "chain_id: x"}

    user, untouched = client_as(monkeypatch, "user")
    assert user.post("/api/v1/chains/save", json=body, headers=headers).status_code == 403
    assert untouched == []

    admin, saved = client_as(monkeypatch, "admin")
    response = admin.post("/api/v1/chains/save", json=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"saved": True, "chain_id": "x"}   # no server path for the browser
    assert saved == ["chain_id: x"]
