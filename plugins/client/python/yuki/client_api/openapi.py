"""Public contract exported by EXT-078 and byte-identical to the approved desktop contract."""

import hashlib
import json
from pathlib import Path

SHA256 = "cfcfefa451b4802388c3d5a6600bd941cd2c3fd09eba4ea5b71bb12be8008141"


def contract():
    original = Path(__file__).with_name("client-api.openapi.json").read_bytes()
    if hashlib.sha256(original).hexdigest() != SHA256:
        raise ValueError("client_contract_changed")
    return original


def client_openapi():
    return json.loads(contract())


def export_openapi(output):
    output.write_bytes(contract())
