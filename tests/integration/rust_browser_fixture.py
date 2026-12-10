"""CWA strong-session fixture plus the minimal native reader pages.

The shared fixture (``tests/python/test_cwa_strong_fixture.py``) owns the
login and ``/ajax/emailstat`` contract; this wrapper only adds the reader
shell the shipped loader activates on (``/read/<id>`` with an injected
``</head>`` and a chapter iframe), mirroring ``edge_trust_smoke.py``.
Run inside the Python fixture image; the Rust API and retained proxy under
test are separate containers from the Rust image.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path


def _load_strong_fixture():
    path = Path(__file__).resolve().with_name("test_cwa_strong_fixture.py")
    spec = importlib.util.spec_from_file_location("test_cwa_strong_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def create_app():
    app = _load_strong_fixture().create_cwa_strong_app()

    @app.get("/read/<int:book_id>")
    def reader(book_id):
        return (
            '<!doctype html><html><head><title>Native Rust reader</title></head>'
            '<body><div id="viewer"><iframe title="Book chapter" '
            'src="/chapter/1"></iframe></div></body></html>'
        )

    @app.get("/chapter/<int:chapter_id>")
    def chapter(chapter_id):
        return (
            '<!doctype html><html lang="en"><head><title>Chapter</title></head>'
            f'<body><p id="native-paragraph">Native Rust browser paragraph '
            f"{chapter_id}.</p></body></html>"
        )

    @app.get("/favicon.ico")
    def favicon():
        return "", 204

    return app


if __name__ == "__main__":  # pragma: no cover - exercised by Docker smoke
    create_app().run(
        host="0.0.0.0",
        port=int(os.environ.get("CWA_FIXTURE_PORT", "8083")),
        debug=False,
        use_reloader=False,
    )
