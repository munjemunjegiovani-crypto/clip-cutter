import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from flask import Blueprint, current_app, jsonify, request, send_file, url_for
from werkzeug.utils import secure_filename

from ..extensions import db
from ..models import Clip, Export, Project
from ..services.analysis import detect_clips
from ..services.export import ExportError, build_merged_video
from ..services.media import (
    InvalidMedia,
    MediaToolUnavailable,
    has_audio_stream,
    probe_duration_seconds,
)
from ..services.progress import get_progress, set_progress
from ..services.thumbnails import ThumbnailError, generate_clip_thumbnail

clips_bp = Blueprint("clips", __name__, url_prefix="/api")

TRUE_VALUES = {"1", "true", "yes", "on"}


def api_error(message, status):
    return jsonify({"error": message}), status


def _clip_data(clip):
    data = clip.to_dict()
    data["thumbnail_url"] = (
        url_for("clips.clip_thumbnail", clip_id=clip.id) if clip.thumbnail_name else None
    )
    return data


def _thumbnail_path(filename):
    return Path(current_app.config["THUMBNAIL_FOLDER"]) / Path(filename).name


def _remove_thumbnail(filename):
    if not filename:
        return
    try:
        _thumbnail_path(filename).unlink(missing_ok=True)
    except OSError:
        current_app.logger.warning("Could not delete clip thumbnail: %s", filename, exc_info=True)


def _as_bool(value, default):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).lower() in TRUE_VALUES


def _read_settings(payload):
    motion = _as_bool(payload.get("motion"), True)
    sound = _as_bool(payload.get("sound"), True)
    if not motion and not sound:
        raise ValueError("Enable motion or sound detection.")

    try:
        sensitivity = int(payload.get("sensitivity", 6))
        min_length = int(payload.get("minLength", 8))
        max_clips = int(payload.get("maxClips", 10))
        target_value = payload.get("target", "all")
        target_seconds = None if target_value in (None, "all") else int(target_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Detection settings must be valid numbers.") from exc

    if not 1 <= sensitivity <= 10:
        raise ValueError("Sensitivity must be between 1 and 10.")
    if not 5 <= min_length <= 60:
        raise ValueError("Minimum clip length must be between 5 and 60 seconds.")
    if not 3 <= max_clips <= 30:
        raise ValueError("Max clips must be between 3 and 30.")
    if target_seconds is not None and target_seconds < 5:
        raise ValueError("Target length must be at least 5 seconds.")

    return {
        "motion": motion,
        "sound": sound,
        "sensitivity": sensitivity,
        "min_length": min_length,
        "max_clips": max_clips,
        "target_seconds": target_seconds,
    }


def _run_detection(app, project_id, video_path, duration_seconds, settings, old_thumbnails):
    """Analyze and save clips in a worker thread so the HTTP request never times out."""
    with app.app_context():
        try:
            candidates = detect_clips(
                video_path,
                duration_seconds,
                settings,
                lambda percent, stage: set_progress(project_id, percent, stage),
            )
        except Exception:
            app.logger.exception("Video analysis failed")
            _fail_project(project_id, "Detection failed.")
            return

        new_thumbnails = []
        try:
            Clip.query.filter_by(project_id=project_id).delete(synchronize_session=False)
            total = max(1, len(candidates))
            for index, candidate in enumerate(candidates):
                set_progress(project_id, 98 + ((index + 1) / total) * 2, "Preparing clips")
                thumbnail_name = None
                midpoint = (candidate["start_seconds"] + candidate["end_seconds"]) / 2
                name = f"{uuid4().hex}.jpg"
                try:
                    generate_clip_thumbnail(video_path, midpoint, _thumbnail_path(name))
                except (ThumbnailError, OSError) as exc:
                    app.logger.warning(
                        "Could not generate thumbnail for %s at %.2fs: %s",
                        video_path,
                        midpoint,
                        exc,
                    )
                else:
                    thumbnail_name = name
                    new_thumbnails.append(name)

                db.session.add(
                    Clip(
                        project_id=project_id,
                        order_index=index,
                        start_seconds=candidate["start_seconds"],
                        end_seconds=candidate["end_seconds"],
                        duration_seconds=candidate["duration_seconds"],
                        score=candidate["score"],
                        kept=True,
                        thumbnail_name=thumbnail_name,
                    )
                )
            project = db.session.get(Project, project_id)
            if project is None:
                db.session.rollback()
                return
            project.status = "complete"
            db.session.commit()
        except Exception:
            db.session.rollback()
            for name in new_thumbnails:
                _remove_thumbnail(name)
            app.logger.exception("Could not save detection results")
            _fail_project(project_id, "Detection results could not be saved.")
            return

        for name in old_thumbnails:
            _remove_thumbnail(name)
        set_progress(project_id, 100, "Detection complete")


def _fail_project(project_id, message):
    project = db.session.get(Project, project_id)
    if project is not None:
        project.status = "failed"
        db.session.commit()
    set_progress(project_id, 0, message)


@clips_bp.post("/projects/<int:project_id>/detect")
def detect(project_id):
    project = db.session.get(Project, project_id)
    if not project:
        return api_error("Project not found.", 404)
    if project.status == "processing":
        return api_error("Detection is already running for this project.", 409)

    try:
        settings = _read_settings(request.get_json(silent=True) or {})
    except ValueError as exc:
        return api_error(str(exc), 400)

    video_path = Path(current_app.config["UPLOAD_FOLDER"]) / project.stored_name
    if not video_path.exists():
        return api_error("The source video is no longer available.", 410)

    old_clips = Clip.query.filter_by(project_id=project.id).all()
    old_thumbnails = [clip.thumbnail_name for clip in old_clips if clip.thumbnail_name]
    existing = [_clip_data(clip) for clip in old_clips]

    set_progress(project.id, 0, "Queued")
    project.status = "processing"
    db.session.commit()

    app = current_app._get_current_object()
    try:
        threading.Thread(
            target=_run_detection,
            args=(
                app,
                project.id,
                video_path,
                project.duration_seconds,
                settings,
                old_thumbnails,
            ),
            name=f"detect-{project.id}",
            daemon=True,
        ).start()
    except RuntimeError:
        _fail_project(project.id, "Detection could not start.")
        return api_error("Detection could not start.", 500)

    return (
        jsonify(
            {
                "project": project.to_dict(),
                "clips": existing,
                "progress": get_progress(project.id),
            }
        ),
        202,
    )


@clips_bp.get("/projects/<int:project_id>/clips")
def list_clips(project_id):
    project = db.session.get(Project, project_id)
    if not project:
        return api_error("Project not found.", 404)

    clips = Clip.query.filter_by(project_id=project.id).order_by(Clip.order_index).all()
    return jsonify(
        {
            "project": project.to_dict(),
            "clips": [_clip_data(clip) for clip in clips],
            "progress": get_progress(project.id),
        }
    )


@clips_bp.get("/clips/<int:clip_id>/thumbnail")
def clip_thumbnail(clip_id):
    clip = db.session.get(Clip, clip_id)
    if not clip or not clip.thumbnail_name:
        return api_error("Thumbnail not found.", 404)

    thumbnail_path = _thumbnail_path(clip.thumbnail_name)
    if not thumbnail_path.exists():
        return api_error("Thumbnail not found.", 404)

    return send_file(thumbnail_path, mimetype="image/jpeg", max_age=0)


@clips_bp.patch("/projects/<int:project_id>/clips/<int:clip_id>")
def update_clip(project_id, clip_id):
    project = db.session.get(Project, project_id)
    if not project:
        return api_error("Project not found.", 404)

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get("kept"), bool):
        return api_error("Provide a boolean kept value.", 400)

    clip = Clip.query.filter_by(id=clip_id, project_id=project_id).first()
    if not clip:
        return api_error("Clip not found.", 404)

    clip.kept = payload["kept"]
    db.session.commit()
    return jsonify({"clip": _clip_data(clip)})


@clips_bp.put("/projects/<int:project_id>/clips/order")
def reorder_clips(project_id):
    project = db.session.get(Project, project_id)
    if not project:
        return api_error("Project not found.", 404)

    payload = request.get_json(silent=True) or {}
    clip_ids = payload.get("clip_ids")
    if not isinstance(clip_ids, list) or not all(
        isinstance(value, int) and not isinstance(value, bool) for value in clip_ids
    ):
        return api_error("Provide an ordered list of clip IDs.", 400)

    clips = Clip.query.filter_by(project_id=project_id).all()
    if sorted(clip_ids) != sorted(clip.id for clip in clips):
        return api_error("Clip IDs must match the project clips exactly.", 400)

    clips_by_id = {clip.id: clip for clip in clips}
    for index, clip_id in enumerate(clip_ids):
        clips_by_id[clip_id].order_index = index

    db.session.commit()
    ordered = Clip.query.filter_by(project_id=project_id).order_by(Clip.order_index).all()
    return jsonify({"clips": [_clip_data(clip) for clip in ordered]})


@clips_bp.post("/projects/<int:project_id>/export")
def export_project(project_id):
    project = db.session.get(Project, project_id)
    if not project:
        return api_error("Project not found.", 404)
    if project.status != "complete":
        return api_error("Run detection before exporting this project.", 409)

    clips = (
        Clip.query.filter_by(project_id=project.id, kept=True)
        .order_by(Clip.order_index)
        .all()
    )
    if not clips:
        return api_error("Keep at least one clip before exporting.", 400)

    source_path = Path(current_app.config["UPLOAD_FOLDER"]) / project.stored_name
    if not source_path.exists():
        return api_error("The source video is no longer available.", 410)

    try:
        audio_available = has_audio_stream(source_path)
    except MediaToolUnavailable:
        current_app.logger.exception("ffprobe is unavailable")
        return api_error("Video inspection is unavailable on this server.", 503)
    except InvalidMedia as exc:
        return api_error(str(exc), 500)

    output_name = f"{uuid4().hex}.mp4"
    output_path = Path(current_app.config["OUTPUT_FOLDER"]) / output_name

    try:
        build_merged_video(source_path, clips, output_path, audio_available)
        duration_seconds = probe_duration_seconds(output_path)
        size_bytes = output_path.stat().st_size
    except (ExportError, OSError):
        current_app.logger.exception("Video export failed")
        return api_error("The merged video could not be rendered.", 500)
    except (InvalidMedia, OSError):
        output_path.unlink(missing_ok=True)
        current_app.logger.exception("Exported video could not be read")
        return api_error("The merged video could not be verified.", 500)

    now = datetime.now(timezone.utc)
    export = Export(
        project_id=project.id,
        filename=output_name,
        clip_count=len(clips),
        size_bytes=size_bytes,
        duration_seconds=duration_seconds,
        status="ready",
        created_at=now,
        expires_at=now + timedelta(hours=current_app.config["FILE_RETENTION_HOURS"]),
    )

    try:
        db.session.add(export)
        db.session.commit()
    except Exception:
        db.session.rollback()
        output_path.unlink(missing_ok=True)
        current_app.logger.exception("Could not save export metadata")
        return api_error("The export could not be saved.", 500)

    data = export.to_dict()
    data["download_url"] = url_for("clips.download_export", export_id=export.id)
    return jsonify({"export": data}), 201


@clips_bp.get("/exports/<int:export_id>/download")
def download_export(export_id):
    export = db.session.get(Export, export_id)
    if not export:
        return api_error("Export not found.", 404)

    output_path = Path(current_app.config["OUTPUT_FOLDER"]) / export.filename
    if not output_path.exists():
        return api_error("The exported video is no longer available.", 410)

    project = db.session.get(Project, export.project_id)
    stem = secure_filename(Path(project.original_name).stem) if project else "clipcutter"
    download_name = f"{stem or 'clipcutter'}-highlights.mp4"
    return send_file(
        output_path,
        mimetype="video/mp4",
        as_attachment=True,
        download_name=download_name,
    )
