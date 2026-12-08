"""Sprechpausen erkennen (Silero-VAD) und Audio in Segmente schneiden.

Der Segmentierer bekommt den Audiostrom in beliebig großen Stücken und gibt
fertige Segmente zurück, sobald eine Sprechpause erkannt ist. Er wird im
Diktatmodus fortlaufend gefüttert und beim Transkribieren einer Datei in
einem Rutsch.
"""

import math
from collections import deque

import numpy as np

from .audio import RATE

FENSTER = 512          # Silero bei 16 kHz: 512 Samples = 32 ms je Schritt
KONTEXT = 64           # Silero v5 braucht die letzten 64 Samples davor
FENSTER_MS = FENSTER * 1000 / RATE


class SileroVad:
    """Sprachwahrscheinlichkeit je 32-ms-Fenster, mit Zustand über Fenster
    hinweg. Eine ONNX-Session kann von mehreren Instanzen geteilt werden
    (der Zustand liegt in der Instanz, nicht in der Session)."""

    def __init__(self, modell: str | None = None, session=None):
        if session is None:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = 1   # winziges Modell, ein Kern reicht
            so.inter_op_num_threads = 1
            session = ort.InferenceSession(modell, so, providers=["CPUExecutionProvider"])
        self.session = session
        self.zuruecksetzen()

    def neu(self) -> "SileroVad":
        """Weitere Instanz mit eigenem Zustand und derselben Session."""
        return SileroVad(session=self.session)

    def zuruecksetzen(self):
        self.zustand = np.zeros((2, 1, 128), dtype=np.float32)
        self.kontext = np.zeros(KONTEXT, dtype=np.float32)

    def wahrscheinlichkeit(self, fenster: np.ndarray) -> float:
        eingabe = np.concatenate([self.kontext, fenster])[None, :]
        ausgabe, self.zustand = self.session.run(
            ["output", "stateN"],
            {"input": eingabe, "state": self.zustand, "sr": np.array(RATE, dtype=np.int64)})
        self.kontext = fenster[-KONTEXT:]
        return float(ausgabe[0, 0])


class Segmentierer:
    """Schneidet einen Audiostrom an Sprechpausen.

    - Sprache beginnt, wenn die VAD-Wahrscheinlichkeit die Schwelle erreicht;
      vorlauf_ms davor werden mitgenommen (Wortanfänge).
    - Ein Segment endet nach stille_ms unter der unteren Schwelle (Hysterese,
      damit kurze Einbrüche mitten im Wort nicht schneiden). Etwas Stille
      bleibt am Ende dran (nachlauf_ms), damit kein Wortende fehlt.
    - Wird ein Segment länger als max_s, wird an der leisesten Stelle der
      zweiten Hälfte geschnitten; der Rest läuft als neues Segment weiter.
    - Segmente mit weniger als min_sprache_ms Sprache werden verworfen
      (Räuspern, Klicks).
    """

    def __init__(self, vad: SileroVad, schwelle=0.5, stille_ms=700, vorlauf_ms=300,
                 nachlauf_ms=300, max_s=25.0, min_sprache_ms=400):
        self.vad = vad
        self.schwelle = schwelle
        self.untere = schwelle - 0.15
        self.stille_n = math.ceil(stille_ms / FENSTER_MS)
        self.nachlauf_n = math.ceil(nachlauf_ms / FENSTER_MS)
        self.max_n = int(max_s * RATE / FENSTER)
        self.min_sprache_n = math.ceil(min_sprache_ms / FENSTER_MS)
        self.vorlauf = deque(maxlen=math.ceil(vorlauf_ms / FENSTER_MS))
        self.rest = np.zeros(0, dtype=np.float32)   # angefangenes Fenster
        self.in_sprache = False
        self.fenster: list[np.ndarray] = []         # aktuelles Segment
        self.probs: list[float] = []
        self.stille = 0                             # Fenster in Folge unter »untere«

    def fuettere(self, samples: np.ndarray) -> list[np.ndarray]:
        """Neue Samples verarbeiten; gibt die dabei fertig gewordenen Segmente zurück."""
        daten = np.concatenate([self.rest, samples.astype(np.float32, copy=False)])
        n = len(daten) // FENSTER
        self.rest = daten[n * FENSTER:]
        fertig = []
        for i in range(n):
            seg = self._fenster(daten[i * FENSTER:(i + 1) * FENSTER])
            if seg is not None:
                fertig.append(seg)
        return fertig

    def ende(self) -> np.ndarray | None:
        """Strom ist zu Ende: laufendes Segment abschließen (oder None)."""
        if self.in_sprache:
            if len(self.rest):
                self.fenster.append(np.pad(self.rest, (0, FENSTER - len(self.rest))))
                self.probs.append(0.0)
            self.rest = np.zeros(0, dtype=np.float32)
            return self._abschliessen(len(self.fenster))
        return None

    # -- intern --------------------------------------------------------------

    def _fenster(self, f: np.ndarray) -> np.ndarray | None:
        p = self.vad.wahrscheinlichkeit(f)
        if not self.in_sprache:
            self.vorlauf.append(f)
            if p >= self.schwelle:
                self.in_sprache = True
                self.fenster = list(self.vorlauf)
                self.probs = [0.0] * (len(self.fenster) - 1) + [p]
                self.vorlauf.clear()
                self.stille = 0
            return None

        self.fenster.append(f)
        self.probs.append(p)
        self.stille = self.stille + 1 if p < self.untere else 0

        if self.stille >= self.stille_n:
            # Ende der Äußerung: etwas Stille behalten, der Rest wird
            # Vorlauf für das nächste Segment.
            ende = len(self.fenster) - self.stille + self.nachlauf_n
            for g in self.fenster[ende:]:
                self.vorlauf.append(g)
            return self._abschliessen(ende)

        if len(self.fenster) >= self.max_n:
            return self._hart_schneiden()
        return None

    def _sprache(self, probs) -> int:
        return sum(1 for p in probs if p >= self.schwelle)

    def _abschliessen(self, ende: int) -> np.ndarray | None:
        fenster, probs = self.fenster[:ende], self.probs[:ende]
        self.in_sprache, self.fenster, self.probs, self.stille = False, [], [], 0
        if self._sprache(probs) < self.min_sprache_n:
            return None
        return np.concatenate(fenster)

    def _hart_schneiden(self) -> np.ndarray:
        """In der zweiten Hälfte an der leisesten Stelle schneiden.

        Bevorzugt die längste zusammenhängende Pause (VAD unter der unteren
        Schwelle) und schneidet in ihrer Mitte. Gibt es keine, das Fenster
        mit dem geringsten Pegel, geglättet über 160 ms – ein einzelnes
        leises Fenster liegt sonst oft mitten in einem Wortanfang."""
        mitte = len(self.fenster) // 2
        laengste, beste = 0, None
        lauf = 0
        for i in range(mitte, len(self.fenster)):
            lauf = lauf + 1 if self.probs[i] < self.untere else 0
            if lauf > laengste:
                laengste, beste = lauf, i - lauf // 2
        if beste is not None and laengste >= 2:
            k = beste
        else:
            pegel = np.array([np.sqrt(np.mean(f ** 2)) for f in self.fenster])
            glatt = np.convolve(pegel, np.ones(5) / 5, mode="same")
            k = mitte + int(np.argmin(glatt[mitte:]))
        teil = np.concatenate(self.fenster[:k + 1])
        self.fenster, self.probs = self.fenster[k + 1:], self.probs[k + 1:]
        self.stille = 0
        for p in reversed(self.probs):
            if p >= self.untere:
                break
            self.stille += 1
        return teil
