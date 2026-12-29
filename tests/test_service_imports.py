"""The service layer + connector must load without a web framework.

The standalone transport imports app.service and
app.local_connector inside the frontend's process, where FastAPI
and pydantic are not installed (docs/STANDALONE_TRANSPORT_DESIGN.md
§6). This test runs the import in a fresh interpreter and asserts
neither framework entered sys.modules — an in-process check would
be meaningless here, since the rest of the suite has already
imported FastAPI.
"""

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_service_layer_imports_no_web_framework():
    code = (
        "import sys\n"
        "import app.service, app.local_connector\n"
        "assert 'fastapi' not in sys.modules, 'fastapi leaked in'\n"
        "assert 'pydantic' not in sys.modules, 'pydantic leaked in'\n"
        "assert 'uvicorn' not in sys.modules, 'uvicorn leaked in'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
