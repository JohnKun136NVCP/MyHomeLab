"""Visión: cámara tapada/movida (sin IA, con Pillow), postura (YOLO-pose, opcional) y
descripción de la escena con un modelo local de Ollama (opcional)."""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import urllib.request

from PIL import Image, ImageFilter, ImageStat

log = logging.getLogger("vigia.vision")


# ------------------------------------------------------------- cámara tapada / movida
def frame_stats(jpg: bytes) -> dict:
    """Brillo, contraste, bordes, si parece modo noche (gris) y una huella de la escena (dHash)."""
    im = Image.open(io.BytesIO(jpg)).convert("RGB")
    im.thumbnail((320, 320))
    g = im.convert("L")
    st = ImageStat.Stat(g)
    edges = ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).mean[0]
    sat = ImageStat.Stat(im.convert("HSV")).mean[1]
    small = g.resize((17, 16), Image.BILINEAR)
    px = list(small.get_flattened_data() if hasattr(small, "get_flattened_data") else small.getdata())
    bits = 0
    for y in range(16):
        for x in range(16):
            bits = (bits << 1) | int(px[y * 17 + x] > px[y * 17 + x + 1])
    return {"mean": st.mean[0], "std": st.stddev[0], "edges": edges, "night": sat < 12, "hash": bits}


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


class Tamper:
    """Recuerda cómo se ve cada cámara (de día y de noche) y avisa si de pronto:
    * se ve toda negra/blanca/lisa (tapada, pintada, con luz encima) → «tamper»
    * enfoca otra cosa durante varias revisiones seguidas (la movieron) → «moved»
    """

    FLAT_STD, FLAT_EDGES = 7.0, 2.5
    MOVED_BITS = 70           # de 256
    STREAK = 3

    def __init__(self) -> None:
        self.base: dict[str, dict] = {}       # cam|día/noche → {"hash", "n"}
        self.streak: dict[str, dict] = {}

    def check(self, cam: str, s: dict) -> str:
        """Regresa '', 'tamper' o 'moved' (solo al cumplir la racha, una vez)."""
        mode = f"{cam}|{'noche' if s['night'] else 'dia'}"
        flat = s["std"] < self.FLAT_STD and s["edges"] < self.FLAT_EDGES
        b = self.base.get(mode)
        st = self.streak.setdefault(cam, {"flat": 0, "moved": 0, "fired": ""})
        if flat:
            st["flat"] += 1
            st["moved"] = 0
            if st["flat"] >= self.STREAK and st["fired"] != "tamper":
                st["fired"] = "tamper"
                return "tamper"
            return ""
        st["flat"] = 0
        if b is None or b["n"] < 5:                    # aprendiendo
            if b is None:
                self.base[mode] = {"hash": s["hash"], "n": 1}
            else:
                b["n"] += 1
                b["hash"] = s["hash"] if hamming(b["hash"], s["hash"]) > self.MOVED_BITS else b["hash"]
            st["fired"] = ""
            return ""
        if hamming(b["hash"], s["hash"]) > self.MOVED_BITS:
            st["moved"] += 1
            if st["moved"] >= self.STREAK and st["fired"] != "moved":
                st["fired"] = "moved"
                self.base[mode] = {"hash": s["hash"], "n": 5}     # la nueva vista es la normal
                return "moved"
            return ""
        st["moved"] = 0
        st["fired"] = ""
        return ""


# ------------------------------------------------------------- postura (trepar)
_pose_model = None


def pose_available() -> bool:
    try:
        import ultralytics  # noqa: F401
        return True
    except ImportError:
        return False


def climbing(kp: list[tuple[float, float, float]]) -> bool:
    """Heurística sobre los 17 puntos COCO (x, y, confianza); y crece hacia abajo.
    Trepar: brazos arriba de la cabeza y una rodilla a la altura de la cadera o más arriba."""
    if len(kp) < 17:
        return False
    ok = lambda i: kp[i][2] > 0.35                      # noqa: E731
    nose, lw, rw, lh, rh, lk, rk = 0, 9, 10, 11, 12, 13, 14
    if not (ok(nose) and (ok(lw) or ok(rw)) and (ok(lh) or ok(rh)) and (ok(lk) or ok(rk))):
        return False
    head = kp[nose][1]
    arms_up = any(ok(w) and kp[w][1] < head for w in (lw, rw))
    hip = min(kp[h][1] for h in (lh, rh) if ok(h))
    knee_up = any(ok(k) and kp[k][1] <= hip + 5 for k in (lk, rk))
    return arms_up and knee_up


def detect_climb(jpg: bytes) -> bool:
    global _pose_model
    if not pose_available():
        return False
    from ultralytics import YOLO
    if _pose_model is None:
        _pose_model = YOLO(os.environ.get("VIGIA_POSE_MODEL", "yolo11n-pose.pt"))
    im = Image.open(io.BytesIO(jpg)).convert("RGB")
    for r in _pose_model(im, verbose=False):
        if r.keypoints is None:
            continue
        for person in r.keypoints.data.tolist():
            if climbing([tuple(p) for p in person]):
                return True
    return False


# ------------------------------------------------------------- descripción con IA local
PROMPT = ("Eres un sistema de seguridad doméstica. Describe en UNA oración en español qué hace la persona o el "
          "vehículo de la imagen (acción, objetos en las manos, si mira o manipula puertas, ventanas, bardas o "
          "cámaras). No describas rasgos físicos, ropa, edad, género ni origen de las personas. Si no hay nada "
          "relevante, responde: «Sin actividad relevante».")


def describe(jpg: bytes, url: str, model: str, timeout: int = 60) -> str:
    if not url or not model:
        return ""
    body = json.dumps({"model": model, "prompt": PROMPT, "stream": False,
                       "images": [base64.b64encode(jpg).decode()], "options": {"temperature": 0.2}}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/api/generate", body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return (json.load(r).get("response") or "").strip()[:300]
    except (OSError, ValueError) as e:
        log.warning("Ollama: %s", e)
        return ""
