import json
from pathlib import Path

import pytest

from backend.app.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def test_seed_has_expected_catalog():
    tasks = json.loads((ROOT / "backend/seeds/tasks.v1.json").read_text())
    assert len(tasks) == 49
    assert len({task["legacyId"] for task in tasks}) == 49
    assert sum(task["frequency"] == "daily" for task in tasks) == 41
    assert sum(task["frequency"] == "weekly" for task in tasks) == 8


def test_frontend_assets_are_external_and_present():
    html = (ROOT / "frontend/index.html").read_text()
    css = (ROOT / "frontend/assets/main.css").read_text()
    assert '<script src="js/app.js" defer></script>' in html
    assert 'href="assets/main.css"' in html
    assert "url(gatos-dia.png)" in css
    assert "url(gatos-noite.png)" in css
    assert (ROOT / "frontend/assets/gatos-dia.png").is_file()
    assert (ROOT / "frontend/assets/gatos-noite.png").is_file()
    assert "taskScene(t)" in (ROOT / "frontend/js/app.js").read_text()
    for name in (
        "gatinhos.webp",
        "banheiro.webp",
        "cozinha.webp",
        "sala.webp",
        "lavanderia.webp",
        "limpeza-geral.webp",
    ):
        assert (ROOT / "frontend/assets/task-scenes" / name).is_file()


def test_origin_accepts_direct_tailnet_http_but_not_lan_http():
    assert Settings.validate_origins("http://100.117.153.120:8088") == "http://100.117.153.120:8088"
    with pytest.raises(ValueError):
        Settings.validate_origins("http://192.168.1.20:8088")
