"""Sicherung je Diktatsitzung: komplette Aufnahme als WAV plus Transkript.

Ordner: ~/.cache/diktat/JJJJ-MM-TT_HHMMSS/ mit aufnahme.wav und
transkript.txt (ein Segment pro Zeile). Beides wird fortlaufend geschrieben,
damit bei einem Absturz höchstens die letzten Sekunden fehlen. Ordner, die
älter als die Aufbewahrungszeit sind, werden beim Start einer Sitzung
gelöscht.
"""

import logging
import re
import shutil
import time
from pathlib import Path

import soundfile as sf

from .audio import RATE

log = logging.getLogger(__name__)

NAME = re.compile(r"^\d{4}-\d\d-\d\d_\d{6}$")


class Sicherung:
    def __init__(self, basis: Path):
        name = time.strftime("%Y-%m-%d_%H%M%S")
        # Nur für mich lesbar: die Aufnahmen sind private Diktate.
        basis.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.ordner = basis / name
        self.ordner.mkdir(mode=0o700, exist_ok=True)
        self.wav = sf.SoundFile(self.ordner / "aufnahme.wav", "w", RATE, 1, "PCM_16")
        self.text = open(self.ordner / "transkript.txt", "a", encoding="utf-8")
        self.rest = b""
        log.info("Sicherung: %s", self.ordner)

    def audio(self, daten: bytes):
        """Rohe s16-Daten anhängen (ungerade Byteanzahl wird gepuffert)."""
        daten = self.rest + daten
        n = len(daten) // 2 * 2
        self.rest = daten[n:]
        if n:
            self.wav.buffer_write(daten[:n], dtype="int16")

    def segment(self, text: str):
        self.text.write(text + "\n")
        self.text.flush()

    def schliessen(self):
        # Erst beim Schließen schreibt soundfile die endgültige Länge in den
        # WAV-Kopf; davor ist die Datei aber auch schon lesbar.
        self.wav.close()
        self.text.close()


def aufraeumen(basis: Path, tage: int):
    """Sitzungsordner löschen, die älter als `tage` sind (nach Ordnername)."""
    if tage <= 0 or not basis.is_dir():
        return
    grenze = time.time() - tage * 86400
    for ordner in basis.iterdir():
        if not (ordner.is_dir() and NAME.match(ordner.name)):
            continue
        try:
            zeit = time.mktime(time.strptime(ordner.name, "%Y-%m-%d_%H%M%S"))
        except ValueError:
            continue
        if zeit < grenze:
            log.info("alte Sicherung gelöscht: %s", ordner.name)
            shutil.rmtree(ordner, ignore_errors=True)
