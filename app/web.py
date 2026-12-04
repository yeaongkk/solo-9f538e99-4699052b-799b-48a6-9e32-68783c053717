"""Flask handover console for the shared artifact volume."""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

try:  # `python app/web.py` or scripts that put app/ on sys.path
    from storage import HandoverError, Store
except ImportError:  # gunicorn `app.web:app` from the image workdir
    from .storage import HandoverError, Store


#: Handover rejection codes that leave the source directory in place and are
#: reported as 409 Conflict to the browser.
HANDOVER_CONFLICT_CODES = {
    "quota_exceeded",
    "name_conflict",
    "billing_temp_space",
}


def create_app() -> Flask:
    app = Flask(__name__)
    store = Store(
        root=os.environ.get("ARTIFACT_ROOT", "/data"),
        quota_file=os.environ.get("QUOTA_FILE"),
    )
    app.config["STORE"] = store

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/projects")
    def api_projects():
        try:
            return jsonify({"projects": store.overview()})
        except HandoverError as exc:
            status = 507 if exc.code == "billing_temp_space" else 400
            return (
                jsonify(
                    {
                        "status": "error",
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    }
                ),
                status,
            )

    @app.post("/api/handover")
    def api_handover():
        payload = request.get_json(silent=True) or {}
        try:
            result = store.handover(
                source=str(payload.get("source", "")),
                target=str(payload.get("target", "")),
                directory=str(payload.get("directory", "")),
            )
        except HandoverError as exc:
            return (
                jsonify(
                    {
                        "status": "error",
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    }
                ),
                409 if exc.code in HANDOVER_CONFLICT_CODES else 400,
            )
        return jsonify(result)

    @app.get("/api/events")
    def api_events():
        return jsonify({"events": store.events()})

    @app.errorhandler(404)
    def not_found(_err):
        return jsonify({"status": "error", "code": "not_found"}), 404

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
