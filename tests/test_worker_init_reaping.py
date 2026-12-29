import pathlib
import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKERS = (
    "worker-scraper",
    "worker-login-recovery",
    "worker-public",
    "worker-maintenance",
    "worker-embed",
)


@pytest.mark.parametrize("worker", WORKERS)
def test_celery_workers_use_init_to_reap_orphaned_processes(worker):
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    service = compose["services"][worker]
    assert service["command"].startswith("celery ")
    assert service.get("init") is True

    overlay = yaml.safe_load((ROOT / "docker-compose.cloud.yml").read_text())
    override = overlay.get("services", {}).get(worker, {})
    assert override.get("init", True) is True
