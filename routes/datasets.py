"""Dataset view, RDF upload, SPARQL proxy."""
import json
import os
import uuid
from pathlib import Path
from flask import (Blueprint, render_template, request, redirect,
                   url_for, flash, jsonify)
from werkzeug.utils import secure_filename
from flask_login import login_required, current_user
from routes.sparql import proxy_query
import config
from services.db import get_db
from services import bulk_loader, triplestore, owl_service, job_runner, sparql_http, access


def _schema_from_file(path: Path):
    """Return list of {name, dtype, sample} dicts from a tabular file."""
    import importlib
    suf = path.suffix.lower()
    try:
        if suf == '.parquet':
            pd = importlib.import_module('pandas')
            df = pd.read_parquet(path, engine='pyarrow').head(5)
        elif suf in ('.csv', '.tsv'):
            pd = importlib.import_module('pandas')
            sep = '\t' if suf == '.tsv' else ','
            df = pd.read_csv(path, sep=sep, nrows=5)
        elif suf in ('.xlsx', '.xls'):
            pd = importlib.import_module('pandas')
            df = pd.read_excel(path, nrows=5)
        elif suf == '.json':
            pd = importlib.import_module('pandas')
            df = pd.read_json(path).head(5)
        else:
            return []
        cols = []
        for col in df.columns:
            sample = df[col].dropna().iloc[0] if not df[col].dropna().empty else ''
            cols.append({'name': col, 'dtype': str(df[col].dtype), 'sample': str(sample)})
        return cols
    except Exception:
        return []

bp = Blueprint("datasets", __name__, url_prefix="/u")


def _get_dataset_or_404(owner_orcid, slug):
    db = get_db()
    return db.execute(
        "SELECT d.*, u.orcid_id, u.name as owner_name "
        "FROM datasets d JOIN users u ON u.id = d.user_id "
        "WHERE u.orcid_id = ? AND d.slug = ?",
        (owner_orcid, slug)
    ).fetchone()


@bp.route("/<owner_orcid>/<slug>")
def view(owner_orcid=None, slug=None):
    if owner_orcid is None:
        owner_orcid = current_user.orcid_id
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds:
        flash("Dataset not found.", "error")
        return redirect(url_for("dashboard.index"))
    if not access.can_read(ds):
        flash("This dataset is private." if access.visibility(ds) == access.PRIVATE
              else "This dataset is visible to signed-in members only.", "error")
        return redirect(url_for("index"))

    # The triple count is deliberately NOT computed here. It is a COUNT(*) over
    # the whole graph, which the store answers in seconds once a dataset is
    # large — 3.4s of a 3.5s page load on a 14M-triple graph — and everything
    # else on this page is already known. The page renders at once and asks for
    # the count separately; see triple_count() below.
    db = get_db()
    shape_count  = db.execute("SELECT COUNT(*) FROM shapes WHERE dataset_id=?", (ds["id"],)).fetchone()[0]
    git_count    = db.execute("SELECT COUNT(*) FROM github_sources WHERE dataset_id=?", (ds["id"],)).fetchone()[0]
    web_count    = db.execute("SELECT COUNT(*) FROM web_sources WHERE dataset_id=?", (ds["id"],)).fetchone()[0]
    return render_template("dataset.html", ds=ds,
                           visibility_choices=access.choices(access.visibility(ds)),
                           delete_job=job_runner.latest_delete(ds["id"]),
                           shape_count=shape_count,
                           source_counts={"git": git_count, "web": web_count})


@bp.route("/<owner_orcid>/<slug>/triple-count")
def triple_count(owner_orcid, slug):
    """How many triples the dataset holds, for the page to fill in once it has it.

    Same visibility rules as the page itself: a dataset does not report its size
    to anyone who could not open it.
    """
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds:
        return jsonify({"error": "Not found"}), 404
    if not access.can_read(ds):
        return jsonify({"error": "This dataset is private"}), 403
    if _is_federation(ds):
        return jsonify({"count": None, "federation": True})
    try:
        n = triplestore.get(ds).count_triples(ds["graph_base"] + "/data")
    except Exception as e:
        return jsonify({"error": str(e)}), 502
    # count_triples answers -1 when the store could not be reached or the query
    # failed; that is "unknown", not "empty", and the page says so.
    return jsonify({"count": n if n >= 0 else None})


def _is_federation(ds):
    """A federation (Comunica) dataset is virtual — it has no store to load into."""
    try:
        return ds["platform"] == "comunica"
    except (KeyError, IndexError, TypeError):
        return False


@bp.route("/<owner_orcid>/<slug>/upload", methods=["GET"])
@login_required
def upload_page(owner_orcid, slug):
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        flash("Not found or not authorized.", "error")
        return redirect(url_for("dashboard.index"))
    if _is_federation(ds):
        flash("Federation datasets query external sources and cannot be uploaded to.", "info")
        return redirect(url_for("datasets.view", owner_orcid=owner_orcid, slug=slug))
    # RDFS reasoning shells out to Jena; OWL RL is a Python package and always
    # available. The page needs to know so it does not offer the one that is not.
    from services import jena_service
    return render_template("upload.html", ds=ds,
                           jena_available=jena_service.is_available(),
                           max_upload_mb=config.MAX_UPLOAD_MB,
                           # Offered only when an agent is actually running, only
                           # to an admin, and only for the store the agent loads:
                           # a fast load stops that store.
                           bulk_loader=(bulk_loader.is_available()
                                        and current_user.is_admin
                                        and ds["platform"] == bulk_loader.STORE_PLATFORM))


@bp.route("/<owner_orcid>/<slug>/mapping", methods=["GET"])
@login_required
def mapping_page(owner_orcid, slug):
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        flash("Not found or not authorized.", "error")
        return redirect(url_for("dashboard.index"))
    filename = request.args.get("file", "")
    filepath = config.UPLOAD_DIR / str(ds["id"]) / filename
    columns  = _schema_from_file(filepath) if filepath.exists() else []
    return render_template("mapping.html", ds=ds, filename=filename, columns=columns)


@bp.route("/<owner_orcid>/<slug>/mapping/preview", methods=["POST"])
@login_required
def mapping_preview(owner_orcid, slug):
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        flash("Not authorized.", "error")
        return redirect(url_for("dashboard.index"))
    raw = request.form.get("mapping_json", "{}")
    try:
        mapping = json.loads(raw)
    except Exception:
        flash("Invalid mapping data.", "error")
        return redirect(url_for("datasets.mapping_page", owner_orcid=owner_orcid, slug=slug))

    # Run Morph-KGC on first 20 rows for preview
    try:
        import morph_kgc, tempfile, yaml as _yaml
        filepath = config.UPLOAD_DIR / str(ds["id"]) / mapping.get("filename", "")
        yarrrml  = _build_yarrrml(mapping)
        with tempfile.TemporaryDirectory() as tmp:
            yfile = Path(tmp) / "mapping.yaml"
            yfile.write_text(yarrrml)
            cfg_ini = (
                f"[CONFIGURATION]\noutput_format = N-TRIPLES\nchunk_size = 20\n\n"
                f"[DataSource]\nmappings = {yfile}\n"
            )
            ifile = Path(tmp) / "config.ini"
            ifile.write_text(cfg_ini)
            g = morph_kgc.materialize(str(ifile))
            preview_ttl = g.serialize(format="turtle")
    except Exception as e:
        preview_ttl = f"# Preview failed: {e}"

    return render_template("mapping_preview.html", ds=ds, mapping=mapping,
                           preview_ttl=preview_ttl)


def _build_yarrrml(m):
    """Generate YARRRML string from mapping config dict."""
    import yaml as _yaml
    doc = {
        "prefixes": {
            "ex"     : m.get("baseUri", "http://example.org/"),
            "xsd"    : "http://www.w3.org/2001/XMLSchema#",
            "rdf"    : "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
            "rdfs"   : "http://www.w3.org/2000/01/rdf-schema#",
            "schema" : "http://schema.org/",
            "dcterms": "http://purl.org/dc/terms/",
        },
        "mappings": {
            m.get("datasetSlug", "dataset"): {
                "sources": [[f"{m.get('filename', 'data.parquet')}~parquet"]],
                "s": f"ex:$({m.get('subjectCol', 'id')})",
                "po": (
                    [["a", f"<{m['typeUri']}>"]] if m.get("typeUri") else []
                ) + [
                    [f"<{col['predUri']}>",
                     f"$({col['name']})@en" if col['dtype'] == '@en'
                     else f"$({col['name']})~iri" if col['dtype'] == 'IRI'
                     else [f"$({col['name']})", col['dtype']]]
                    for col in m.get("columns", []) if col.get("predUri")
                ],
            }
        }
    }
    return _yaml.dump(doc, allow_unicode=True, sort_keys=False)


@bp.route("/<owner_orcid>/<slug>/fdp-meta", methods=["GET"])
@login_required
def fdp_meta_page(owner_orcid, slug):
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        flash("Not found or not authorized.", "error")
        return redirect(url_for("dashboard.index"))
    return render_template("fdp_meta.html", ds=ds)


@bp.route("/<owner_orcid>/<slug>/fdp-meta", methods=["POST"])
@login_required
def update_fdp_meta(owner_orcid, slug):
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        flash("Not authorized.", "error")
        return redirect(url_for("dashboard.index"))
    db = get_db()
    db.execute(
        "UPDATE datasets SET fdp_license=?, fdp_version=?, fdp_keywords=?, fdp_theme=? "
        "WHERE id=?",
        (
            request.form.get("fdp_license", "").strip() or "https://creativecommons.org/licenses/by/4.0/",
            request.form.get("fdp_version", "").strip() or "1.0",
            request.form.get("fdp_keywords", "").strip(),
            request.form.get("fdp_theme", "").strip(),
            ds["id"],
        )
    )
    db.commit()
    flash("FDP metadata saved.", "success")
    return redirect(url_for("datasets.view", owner_orcid=owner_orcid, slug=slug))


@bp.route("/<owner_orcid>/<slug>/visibility", methods=["POST"])
@login_required
def update_visibility(owner_orcid, slug):
    """Change who may see the dataset. Owner only."""
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        flash("Not authorized.", "error")
        return redirect(url_for("dashboard.index"))
    choice = request.form.get("visibility", "")
    if choice not in access.choices(access.visibility(ds)):
        flash(f"Unknown visibility {choice!r}.", "error")
        return redirect(url_for("datasets.view", owner_orcid=owner_orcid, slug=slug))
    is_public, members_only = access.columns_for(choice)
    db = get_db()
    db.execute("UPDATE datasets SET is_public=?, members_only=? WHERE id=?",
               (is_public, members_only, ds["id"]))
    db.commit()
    flash(f"Visibility set to {choice}.", "success")
    return redirect(url_for("datasets.view", owner_orcid=owner_orcid, slug=slug))


@bp.route("/<owner_orcid>/<slug>/upload", methods=["POST"])
@login_required
def upload(owner_orcid, slug):
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        return jsonify({"error": "Not found or not authorized"}), 403

    if _is_federation(ds):
        return jsonify({"error": "Federation datasets are virtual — edit their "
                                 "sources instead of uploading."}), 400

    f = request.files.get("rdf_file")
    if not f:
        return jsonify({"error": "No file provided"}), 400

    ext = Path(f.filename).suffix.lower()
    if ext not in config.ALLOWED_UPLOAD_EXTENSIONS:
        return jsonify({"error": f"Unsupported format: {ext}"}), 400

    upload_dir = config.UPLOAD_DIR / str(current_user.id) / slug
    upload_dir.mkdir(parents=True, exist_ok=True)
    # Keep the whole name, not just the final suffix: "data.nt.gz" saved as
    # "<uuid>.gz" loses the .nt, and the job then has to guess the syntax of
    # what it decompresses.
    file_path = upload_dir / f"{uuid.uuid4().hex}_{secure_filename(f.filename)}"
    f.save(str(file_path))

    apply_owl    = request.form.get("apply_owl") == "true"
    owl_regime   = request.form.get("owl_regime", "OWL_RL")
    replace_data = request.form.get("replace_data") == "true"
    graph_uri    = ds["graph_base"] + "/data"

    # Always use async job pipeline — avoids HTTP timeouts for large/slow files
    job_id = job_runner.submit(
        dataset_id=ds["id"],
        user_id=current_user.id,
        file_path=file_path,
        graph_uri=graph_uri,
        apply_owl=apply_owl,
        owl_regime=owl_regime,
        replace_data=replace_data,
    )
    return jsonify({"job_id": job_id, "graph": graph_uri})


@bp.route("/<owner_orcid>/<slug>/bulk-load", methods=["POST"])
@login_required
def bulk_load(owner_orcid, slug):
    """Hand an already-uploaded file to the loader agent.

    Admin-only, because the store is stopped for the duration and every
    dataset's endpoint goes down with it — that is a decision about the
    platform, not about one dataset. Note this is not the security boundary:
    an attacker running code in this app would not come through here at all.
    What bounds the agent is the agent (deploy/loader-agent/agent.sh).
    """
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        return jsonify({"error": "Not found or not authorized"}), 403
    if not current_user.is_admin:
        return jsonify({"error": "A fast load stops the triplestore, so every dataset "
                                 "goes offline while it runs. Only an admin can start one."}), 403
    if not bulk_loader.is_available():
        return jsonify({"error": "The bulk loader is not running on this server."}), 501
    # The agent is configured with one store's container and volume. Loading a
    # Fuseki dataset through it would write the triples into Oxigraph under that
    # dataset's graph URI — the wrong store, and invisible to the dataset that
    # asked for them.
    if ds["platform"] != bulk_loader.STORE_PLATFORM:
        return jsonify({"error": f"The bulk loader serves {bulk_loader.STORE_PLATFORM} "
                                 f"datasets; this one is on {ds['platform']}."}), 400

    f = request.files.get("rdf_file")
    if not f:
        return jsonify({"error": "No file provided"}), 400
    if not bulk_loader.rdf_format(f.filename):
        return jsonify({"error": "The bulk loader reads .nt, .nq and .ttl, "
                                 "optionally gzipped."}), 400

    upload_dir = config.UPLOAD_DIR / str(current_user.id) / slug
    upload_dir.mkdir(parents=True, exist_ok=True)
    file_path = upload_dir / f"{uuid.uuid4().hex}_{secure_filename(f.filename)}"
    f.save(str(file_path))

    optimise = request.form.get("optimise") == "true"
    # The same "Replace existing data" checkbox the ordinary upload reads. It
    # used to be ignored here, silently: the box sits directly above the button,
    # so a fast load appended while the page said it would replace.
    replace = request.form.get("replace_data") == "true"
    ok, result = bulk_loader.submit(file_path, ds["graph_base"] + "/data",
                                    optimise=optimise, replace=replace)
    if not ok:
        file_path.unlink(missing_ok=True)
        return jsonify({"error": result}), 500
    return jsonify({"request_id": result})


@bp.route("/<owner_orcid>/<slug>/bulk-load/status/<request_id>")
@login_required
def bulk_load_status(owner_orcid, slug, request_id):
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id or not current_user.is_admin:
        return jsonify({"error": "Not authorized"}), 403
    st = bulk_loader.status(request_id)
    if st is None:
        return jsonify({"status": "queued"})
    return jsonify(st)


@bp.route("/<owner_orcid>/<slug>/upload/status/<job_id>")
@login_required
def upload_status(owner_orcid, slug, job_id):
    """Poll endpoint for async upload job status."""
    status = job_runner.get_status(job_id)
    if status is None:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(status)


@bp.route("/<owner_orcid>/<slug>/sparql", methods=["GET", "POST"])
def sparql_endpoint(owner_orcid, slug):
    """Proxy SPARQL requests, confined to this dataset's own named graphs."""
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds:
        return jsonify({"error": "Dataset not found"}), 404

    # Visibility applies to the editor as well as the query, since the editor
    # page itself discloses the dataset's metadata.
    if not access.can_read(ds):
        return jsonify({"error": "This dataset is private"}), 403

    # A GET with ?query= is a SPARQL request under the SPARQL 1.1 Protocol, but
    # it is also how the editor is opened with a query pre-filled. Tell them
    # apart by what the caller asks for: a browser says text/html, a SPARQL
    # client does not. Without this, every GET client (and anything redirected
    # here from the old QLever endpoints) receives the editor page instead of
    # results.
    if request.method == "GET":
        query = request.args.get("query", "")
        wants_html = "text/html" in request.headers.get("Accept", "")
        if not query or wants_html:
            return render_template("yasgui.html", ds=ds, preload_query=query)
    elif request.mimetype == "application/sparql-query":
        # SPARQL 1.1 Protocol gives two ways to POST a query: form-encoded with
        # a "query" field (2.1.2), and the query as the raw request body under
        # this content type (2.1.3). Only the form was read, so every client
        # using the direct form got "No query provided" — including QLever's
        # SERVICE, which is how a federated query arrives here at all. Koetai
        # sends queries to its own stores this way (sparql_http.py), so it
        # spoke the protocol outbound while refusing it inbound.
        query = request.get_data(as_text=True)
    else:
        query = request.form.get("query", "")

    if not query:
        return jsonify({"error": "No query provided"}), 400

    return proxy_query(triplestore.get(ds), query, triplestore.dataset_scope(ds))


@bp.route("/<owner_orcid>/<slug>/browse")
def browse(owner_orcid, slug):
    """Graph browser (miller-browser) over this dataset's own SPARQL endpoint."""
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds:
        return jsonify({"error": "Dataset not found"}), 404
    # Same rule as the endpoint it queries.
    if not access.can_read(ds):
        return jsonify({"error": "This dataset is private"}), 403

    tiles = None
    if config.MAP_TILE_URL:
        tiles = {"url": config.MAP_TILE_URL,
                 "attribution": config.MAP_TILE_ATTRIBUTION,
                 "maxZoom": config.MAP_TILE_MAX_ZOOM}
    return render_template("browse.html", ds=ds, tiles=tiles)


def _remove_upload_dir(ds):
    """Delete the dataset's uploaded source files along with the dataset.

    Deleting a dataset used to drop its graphs and its database row and leave
    every file that had ever been uploaded to it on disk, unreferenced and
    invisible — the only trace being a directory named after a slug that no
    longer existed.
    """
    target = (config.UPLOAD_DIR / str(ds["user_id"]) / ds["slug"]).resolve()
    root   = config.UPLOAD_DIR.resolve()
    # A slug is constrained at creation, but resolve-and-check is cheap and this
    # is an rmtree.
    if root not in target.parents or not target.is_dir():
        return
    shutil.rmtree(target, ignore_errors=True)


@bp.route("/<owner_orcid>/<slug>/delete", methods=["POST"])
@login_required
def delete(owner_orcid, slug):
    ds = _get_dataset_or_404(owner_orcid, slug)
    if not ds or ds["user_id"] != current_user.id:
        flash("Not found or not authorized.", "error")
        return redirect(url_for("dashboard.index"))

    # The drop runs as a background job (see job_runner._process_delete): on a
    # large dataset it takes as long as the load did, and a request waiting for
    # it was abandoned by the browser while the store carried on. `force` is the
    # second step offered when a delete has failed, for a store retired for good.
    force = request.form.get("force") == "1"
    job_runner.submit_delete(ds["id"], current_user.id, ds["graph_base"], force=force)
    flash(f"Deleting '{ds['label']}'. A large dataset takes a while; it leaves "
          f"this list when it is gone.", "info")
    return redirect(url_for("dashboard.index"))
