import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def load_fixture(group, name):
    return json.loads((FIXTURES / group / f"{name}.json").read_bytes())


def demo_settings():
    return load_fixture("scenarios", "espo")


def espo_release(release_id):
    return next(release for release in load_fixture("public", "espo")["releases"]
                if release["id"] == release_id)
