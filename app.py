#!/usr/bin/env python3
"""Koetai Platform — main Flask application."""

import os
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "0")  # enforce HTTPS in prod

from flask import Flask, render_template, redirect, url_for, request, Response
from flask_login import LoginManager
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

import json as _json
import config
from services.db import init_db, get_db, close_db
from models import User
from services import access

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = config.SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_MB * 1024 * 1024

CORS(app)

# ── Jinja filters ─────────────────────────────────────────────────────────────
@app.template_filter("from_json")
def from_json_filter(value):
    try:
        return _json.loads(value) if value else []
    except Exception:
        return []

@app.template_filter("visibility")
def visibility_filter(ds):
    """'public', 'internal' or 'private' — see services/access.py."""
    return access.visibility(ds)

app.jinja_env.globals["visibility_labels"] = access.LABELS

# ── Flask-Login ───────────────────────────────────────────────────────────────
login_manager = LoginManager(app)
login_manager.login_view  = "auth.login"
login_manager.login_message = "Please sign in with your ORCID iD."

@login_manager.user_loader
def load_user(user_id):
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
    return User.from_row(row) if row else None

if config.IS_LOCAL:
    from flask_login import login_user, current_user
    from services.db import get_local_user_row

    @app.before_request
    def _sign_in_local_user():
        """A local install has exactly one user and no sign-in step.

        Doing this here rather than stubbing login_required means every
        @login_required route and every current_user reference keeps working
        untouched, and community mode is completely unaffected.
        """
        if not current_user.is_authenticated:
            row = get_local_user_row()
            if row:
                login_user(User.from_row(row))

# ── Blueprints ────────────────────────────────────────────────────────────────
from routes.auth      import bp as auth_bp
from routes.dashboard import bp as dashboard_bp
from routes.datasets  import bp as datasets_bp
from routes.shapes    import bp as shapes_bp
from routes.examples  import bp as examples_bp
from routes.sparqlist import bp as sparqlist_bp
from routes.github      import bp as github_bp
from routes.web_sources import bp as web_sources_bp
from routes.fdp        import bp as fdp_bp
from routes.sparql     import bp as sparql_bp, store_summaries

app.register_blueprint(auth_bp)
app.register_blueprint(dashboard_bp)
app.register_blueprint(datasets_bp)
app.register_blueprint(shapes_bp)
app.register_blueprint(examples_bp)
app.register_blueprint(sparqlist_bp)
app.register_blueprint(github_bp)
app.register_blueprint(web_sources_bp)
app.register_blueprint(fdp_bp)
app.register_blueprint(sparql_bp)

# ── Main routes ───────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/help")
def helppage():
    # The upload limit is stated in the docs, so read it from config rather than
    # letting a number in prose drift away from the one being enforced.
    return render_template("help.html", max_upload_mb=config.MAX_UPLOAD_MB)

@app.route("/mangal")
def mangal():
    """The Mangal — directory of Koetai instances across the network.

    Content-negotiated: `Accept: text/turtle` returns the registry as a
    dcat:Catalog of dcat:DataService nodes; otherwise the HTML directory.
    """
    from services import mangal as mangal_svc
    instances = mangal_svc.load_instances()
    accept = request.headers.get("Accept", "")
    if "text/turtle" in accept or "application/rdf+xml" in accept:
        ttl = mangal_svc.to_turtle(instances)
        r = Response(ttl, mimetype="text/turtle")
        r.headers["Content-Disposition"] = "inline"
        return r
    return render_template("mangal.html",
                           instances=instances,
                           mangal_url=mangal_svc.MANGAL_URL)

@app.route("/health")
def health():
    return {"status": "ok"}

@app.route("/endpoints")
def endpoints():
    """Listing of the SPARQL endpoints the caller may see, grouped by owner.

    Public ones for everyone; signed in, also internal ones and the caller's own
    private ones — the same rule as the endpoints themselves.
    """
    db = get_db()
    readable, params = access.readable_sql("d")
    rows = db.execute(
        f"""SELECT d.id, d.slug, d.label, d.description, d.graph_base,
                  d.platform, d.created_at, d.is_public, d.members_only,
                  u.orcid_id, u.name as owner_name
           FROM datasets d
           JOIN users u ON u.id = d.user_id
           WHERE {readable}
           ORDER BY u.name, u.orcid_id, d.label""",
        params,
    ).fetchall()

    # Group by owner
    owners = {}
    for r in rows:
        key = r["orcid_id"]
        if key not in owners:
            owners[key] = {"orcid_id": r["orcid_id"],
                           "name": r["owner_name"] or r["orcid_id"],
                           "datasets": []}
        owners[key]["datasets"].append(dict(r))

    return render_template("endpoints.html", owners=list(owners.values()),
                           stores=store_summaries())


@app.route("/sparql-editor")
def sparql_editor():
    """Multi-endpoint SPARQL editor — select any dataset the caller may see."""
    db = get_db()
    readable, params = access.readable_sql("d")
    datasets = db.execute(
        f"""SELECT d.id, d.slug, d.label, d.graph_base, d.platform,
                  d.is_public, d.members_only,
                  u.orcid_id, u.name as owner_name
           FROM datasets d
           JOIN users u ON u.id = d.user_id
           WHERE {readable}
           ORDER BY u.name, d.label""",
        params,
    ).fetchall()
    return render_template("sparql_editor.html", datasets=[dict(d) for d in datasets],
                           stores=store_summaries())

# ── Init ──────────────────────────────────────────────────────────────────────
app.teardown_appcontext(close_db)

with app.app_context():
    init_db()
    # A job still marked running belongs to a process that is gone; nothing
    # would ever advance it. Do this before serving, so a stale row cannot be
    # mistaken for work in progress.
    from services import job_runner as _job_runner
    _orphaned = _job_runner.reclaim_orphaned()
    if _orphaned:
        print(f"[koetai] marked {_orphaned} interrupted upload job(s) as failed")

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=3002, debug=False)
