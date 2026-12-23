"""Progress of the import in hand: the import request reports it, the page polls it. The bar only moves forward."""
import threading

_state, _lock, _here = {}, threading.Lock(), threading.local()


def start(token):
    """The import of this request reports under this token."""
    _here.token = token
    with _lock:
        _state[token] = {"percent": 0, "text": "Starting"}


def report(percent, text):
    """Move the bar of the import in hand forward (never back) and say what is being done; nothing when no import is being tracked."""
    token = getattr(_here, "token", None)
    if token:
        with _lock:
            _state[token] = {"percent": max(percent, _state[token]["percent"]), "text": text}


def finish():
    token = getattr(_here, "token", None)
    _here.token = None
    if token:
        with _lock:
            _state[token] = {"percent": 100, "text": "Done"}


def read(token):
    with _lock:
        return dict(_state.get(token, {"percent": 0, "text": ""}))
