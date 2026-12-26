"""Export the public API using a throwaway profile. Never read a real case."""

import json
import tempfile
from pathlib import Path

from manosaba_mcp.config import Settings
from manosaba_mcp.web import create_app

if __name__ == "__main__":
    output = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
    with tempfile.TemporaryDirectory() as temp:
        spec = create_app(Settings(home=Path(temp), service=None)).openapi()
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(output)
