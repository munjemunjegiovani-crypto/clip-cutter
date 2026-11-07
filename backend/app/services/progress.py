import threading

_lock = threading.Lock()
_progress = {}


def set_progress(project_id, percent, stage):
    with _lock:
        _progress[project_id] = {
            "percent": round(max(0.0, min(100.0, float(percent))), 1),
            "stage": stage,
        }


def get_progress(project_id):
    with _lock:
        current = _progress.get(project_id)
        return dict(current) if current else {"percent": 0.0, "stage": "Queued"}
