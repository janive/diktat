"""Austauschbare Spracherkennung.

Jedes Backend hat einen Namen und eine Methode erkenne(samples) -> str;
samples sind float32, 16 kHz mono, bereits normalisiert. Die Methode ist
blockierend und wird vom Dienst in einem Thread aufgerufen.
"""

import logging
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np
import soundfile as sf

from .audio import RATE

log = logging.getLogger(__name__)


class Parakeet:
    """Parakeet TDT 0.6B v3 INT8 über onnx-asr (Standard, Sieger Stufe 0)."""

    name = "parakeet-v3-int8"

    def __init__(self, konfig: dict):
        import onnx_asr
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = konfig["threads"]
        self.modell = onnx_asr.load_model(
            "nemo-parakeet-tdt-0.6b-v3", konfig["modell"], quantization="int8",
            sess_options=so, providers=["CPUExecutionProvider"])
        # Aufwärmlauf: der erste echte Satz soll nicht langsamer sein.
        self.modell.recognize(np.zeros(RATE, dtype=np.float32), sample_rate=RATE)

    def erkenne(self, samples: np.ndarray) -> str:
        return self.modell.recognize(samples, sample_rate=RATE).strip()


class Whisper:
    """Whisper large-v3-turbo über whisper.cpp (genauer, aber 6–8 s je Satz).

    whisper-cli lädt das Modell bei jedem Aufruf; das Modell liegt danach im
    Seitencache, das Laden kostet dann nur Millisekunden."""

    name = "whisper-large-v3-turbo"

    def __init__(self, konfig: dict):
        self.konfig = konfig
        for pfad in (konfig["cli"], konfig["modell"]):
            if not Path(pfad).exists():
                raise FileNotFoundError(pfad)

    def erkenne(self, samples: np.ndarray) -> str:
        k = self.konfig
        with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
            sf.write(tmp.name, samples, RATE, subtype="PCM_16")
            p = subprocess.run(
                [k["cli"], "-m", k["modell"], "-f", tmp.name, "-l", k["sprache"],
                 "-t", str(k["threads"]), "-nt", "-np"],
                check=True, capture_output=True, text=True)
        return " ".join(p.stdout.split())


BACKENDS = {"parakeet": Parakeet, "whisper": Whisper}


def lade(konfig: dict):
    name = konfig["dienst"]["backend"]
    if name not in BACKENDS:
        raise ValueError(f"unbekanntes Backend »{name}« (möglich: {', '.join(BACKENDS)})")
    t = time.perf_counter()
    backend = BACKENDS[name](konfig[name])
    log.info("Backend %s geladen in %.1f s", backend.name, time.perf_counter() - t)
    return backend
