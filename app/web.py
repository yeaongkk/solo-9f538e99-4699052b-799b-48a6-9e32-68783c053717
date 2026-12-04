"""Flask handover console for the shared artifact volume."""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from storage import HandoverError, Store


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
        return jsonify({"projects": store.overview()})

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
                409 if exc.code in {"quota_exceeded", "name_conflict"} else 400,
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
