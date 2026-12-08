"""JSON-Zeilenprotokoll zwischen diktat.el und diktatd.

Jede Nachricht ist ein JSON-Objekt in genau einer Zeile (UTF-8, Zeilenende \\n).

Befehle (Emacs -> Dienst):
  {"cmd": "start", "mode": "ptt"}          Push-to-Talk
  {"cmd": "start", "mode": "diktat"}       fortlaufendes Diktat
  {"cmd": "datei", "pfad": "/…/x.wav"}     Audiodatei transkribieren
  {"cmd": "stop"}
  {"cmd": "abbrechen"}
  {"cmd": "status"}

Ereignisse (Dienst -> Emacs):
  {"event": "bereit", "backend": "..."}       nach dem Verbinden
  {"event": "aufnahme", "modus": "...", "geraet": "...", "hinweis": "..."}
                                               Aufnahme läuft; »hinweis« nur,
                                               wenn auf das Standardgerät
                                               ausgewichen wurde
  {"event": "erkenne"}                         Aufnahme beendet, Erkennung läuft
  {"event": "segment", "nr": 1, "text": "..."}  im Diktat fortlaufend, nr zählt hoch
  {"event": "hinweis", "meldung": "..."}      nur anzeigen, Sitzung läuft weiter
  {"event": "fertig"}                          Sitzung abgeschlossen
  {"event": "abgebrochen"}                     Sitzung verworfen, kein Text
  {"event": "status", "zustand": "...", ...}   Antwort auf "status"
  {"event": "fehler", "meldung": "..."}       auch bei stummer Aufnahme;
                                               während »erkenne« folgt danach
                                               noch »fertig«
"""

import json

BEFEHLE = {"start", "stop", "abbrechen", "status", "datei"}
MODI = {"ptt", "diktat"}


class ProtokollFehler(Exception):
    pass


def kodiere(event: str, **felder) -> bytes:
    return (json.dumps({"event": event, **felder}, ensure_ascii=False) + "\n").encode()


def dekodiere(zeile: bytes) -> dict:
    try:
        nachricht = json.loads(zeile)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ProtokollFehler(f"kein gültiges JSON: {e}") from None
    if not isinstance(nachricht, dict) or nachricht.get("cmd") not in BEFEHLE:
        raise ProtokollFehler(f"unbekannter Befehl: {zeile[:80]!r}")
    return nachricht
