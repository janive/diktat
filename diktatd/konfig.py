"""Konfiguration aus ~/.config/diktat/config.toml.

Jeder Wert hat einen Standard; die Datei muss nur enthalten, was abweicht.
"""

import copy
import logging
import os
import tomllib
from pathlib import Path

log = logging.getLogger(__name__)

DATEN = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "diktat"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "diktat"
KONFIG_DATEI = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "diktat/config.toml"

STANDARD = {
    "dienst": {
        "backend": "parakeet",       # parakeet | whisper
        "leerlauf_min": 30,          # nur bei Socket-Aktivierung; 0 = nie beenden
    },
    "aufnahme": {
        # Teil des Gerätenamens (pw-dump: node.description oder node.name).
        # Leer = PipeWire-Standardgerät.
        "geraet": "HyperX Cloud III",
        # Ist das Gerät nicht da (z. B. Laptop nicht am Dock), das
        # PipeWire-Standardgerät nehmen statt einen Fehler zu melden.
        "ausweichen": True,
        # Liegt der höchste Ausschlag einer Aufnahme darunter, gilt sie als
        # stumm: keine Erkennung, stattdessen eine Warnung an Emacs.
        "stille_dbfs": -50.0,
        # Nach »stop« noch so lange weiter aufnehmen, damit die letzte Silbe
        # nicht abgeschnitten wird (man drückt oft schon beim letzten Wort).
        "nachlauf_ms": 200,
    },
    "diktat": {
        # Segmentierung im fortlaufenden Diktat (Silero-VAD)
        "vad_modell": str(DATEN / "modelle/silero-vad/silero_vad.onnx"),
        "schwelle": 0.5,          # VAD-Wahrscheinlichkeit für »Sprache«
        "stille_ms": 700,         # so lange Pause beendet ein Segment
        "vorlauf_ms": 300,        # vor Sprachbeginn mitnehmen
        "max_segment_s": 25.0,    # harte Obergrenze, Schnitt an leisester Stelle
        "min_sprache_ms": 400,    # kürzere Segmente verwerfen (Räuspern)
    },
    "sicherung": {
        # Diktatsitzungen: Aufnahme + Transkript in ordner/JJJJ-MM-TT_HHMMSS/
        "aktiv": True,
        "ordner": str(CACHE),
        "tage": 14,               # ältere Sitzungen automatisch löschen
    },
    "normalisierung": {
        "aktiv": True,
        "hochpass_hz": 60,
        "ziel_dbfs": -20.0,
        "spitze_dbfs": -1.0,
        "max_verstaerkung_db": 30.0,
    },
    "parakeet": {
        "modell": str(DATEN / "modelle/parakeet-tdt-0.6b-v3-int8"),
        "threads": 8,
    },
    "whisper": {
        "cli": str(DATEN / "whisper.cpp/build/bin/whisper-cli"),
        "modell": str(DATEN / "modelle/whisper/ggml-large-v3-turbo-q8_0.bin"),
        "sprache": "de",
        "threads": 8,
    },
}


def lade(datei: Path = KONFIG_DATEI) -> dict:
    """Standardwerte, überlagert von der Konfigurationsdatei (falls vorhanden)."""
    konfig = copy.deepcopy(STANDARD)
    eigene = {}
    if datei.exists():
        with open(datei, "rb") as f:
            eigene = tomllib.load(f)
        log.info("Konfiguration gelesen: %s", datei)
    else:
        log.info("keine Konfigurationsdatei %s, nutze Standardwerte", datei)
    for abschnitt, werte in eigene.items():
        if abschnitt not in konfig or not isinstance(werte, dict):
            log.warning("unbekannter Abschnitt [%s] in %s", abschnitt, datei)
            continue
        for schluessel, wert in werte.items():
            if schluessel not in konfig[abschnitt]:
                log.warning("unbekannter Schlüssel %s.%s in %s", abschnitt, schluessel, datei)
            konfig[abschnitt][schluessel] = wert
    for abschnitt, schluessel in (("parakeet", "modell"), ("whisper", "cli"), ("whisper", "modell"),
                                  ("diktat", "vad_modell"), ("sicherung", "ordner")):
        konfig[abschnitt][schluessel] = str(Path(konfig[abschnitt][schluessel]).expanduser())
    return konfig
