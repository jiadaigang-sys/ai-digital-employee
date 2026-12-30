"""第 01 步基础冒烟测试：验证 FastAPI 工厂与路由注册正常。"""

from fastapi.testclient import TestClient
from app.main import create_app


def test_health_endpoint():
    app = create_app()
    with TestClient(app) as client:
        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "started"
        assert "postgres_checkpointer" in body
