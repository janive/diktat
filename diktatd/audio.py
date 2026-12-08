"""Aufnahme über pw-record und Pegelnormalisierung.

Die Normalisierung wird auch vom Benchmark (bench/vergleich.py) benutzt,
damit Messung und Betrieb exakt dasselbe Verfahren verwenden.
"""

import asyncio
import json
import logging
import os
import signal

import numpy as np

log = logging.getLogger(__name__)

RATE = 16000


# ---------------------------------------------------------------------------
# Normalisierung
# ---------------------------------------------------------------------------

def _db(x: float) -> float:
    return 20 * np.log10(max(x, 1e-12))


def normalisiere(x: np.ndarray, hochpass_hz=60, ziel_dbfs=-20.0, spitze_dbfs=-1.0,
                 max_verstaerkung_db=30.0, rate=RATE):
    """Pegel vereinheitlichen. Gibt (samples, info) zurück.

    1. Hochpass im Frequenzbereich (weiche Flanke von hochpass_hz/2 bis
       hochpass_hz): entfernt Gleichanteil und Trittschall. Manche Mikrofone
       liefern einen starken DC-Versatz, der sonst mitverstärkt würde.
    2. Sprachpegel messen: RMS über 20-ms-Blöcke; als Sprache zählen Blöcke
       höchstens 30 dB unter dem lauten Bereich (95. Perzentil).
    3. Eine feste Verstärkung auf ziel_dbfs (höchstens max_verstaerkung_db,
       damit reine Stille nicht zu Rauschen aufgeblasen wird).
    4. Weicher Begrenzer: oberhalb des Knies tanh-Kurve bis spitze_dbfs.
    """
    x = np.asarray(x, dtype=np.float64)
    n = len(x)
    if n < rate // 50:
        return x.astype(np.float32), {"verstaerkung_db": 0.0, "sprache_vorher_db": None,
                                      "begrenzt_anteil": 0.0}

    spektrum = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1 / rate)
    rampe = np.clip((f - hochpass_hz / 2) / (hochpass_hz / 2), 0, 1)
    spektrum *= 0.5 - 0.5 * np.cos(np.pi * rampe)
    x = np.fft.irfft(spektrum, n)

    b = rate // 50
    bloecke = x[: n // b * b].reshape(-1, b)
    rms = np.sqrt((bloecke ** 2).mean(axis=1))
    schwelle = np.percentile(rms, 95) * 10 ** (-30 / 20)
    sprache = rms[rms >= schwelle]
    sprach_rms = float(np.sqrt((sprache ** 2).mean())) if len(sprache) else 0.0

    verstaerkung_db = min(ziel_dbfs - _db(sprach_rms), max_verstaerkung_db)
    y = x * 10 ** (verstaerkung_db / 20)

    grenze = 10 ** (spitze_dbfs / 20)
    knie = 0.5 * grenze
    a = np.abs(y)
    ueber = a > knie
    a[ueber] = knie + (grenze - knie) * np.tanh((a[ueber] - knie) / (grenze - knie))
    y = np.sign(y) * a

    return y.astype(np.float32), {
        "sprache_vorher_db": round(float(_db(sprach_rms)), 1),
        "verstaerkung_db": round(float(verstaerkung_db), 1),
        "begrenzt_anteil": round(float(ueber.mean()) * 100, 2),
    }


# ---------------------------------------------------------------------------
# Gerätewahl
# ---------------------------------------------------------------------------

class GeraetFehler(Exception):
    pass


async def finde_geraet(suchbegriff: str, ausweichen: bool) -> tuple[str | None, str, bool]:
    """Aufnahmegerät bestimmen. Gibt (ziel, beschreibung, ausgewichen) zurück.

    ziel ist der node.name der ersten Audioquelle, deren Name oder
    Beschreibung den Suchbegriff enthält (Groß-/Kleinschreibung egal), oder
    None für das PipeWire-Standardgerät (das in pavucontrol markierte).
    Wird das Wunschgerät nicht gefunden, nimmt die Funktion bei
    ausweichen=True das Standardgerät, sonst gibt es einen GeraetFehler."""
    proc = await asyncio.create_subprocess_exec(
        "pw-dump", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    ausgabe, _ = await proc.communicate()
    quellen = {}        # node.name -> Beschreibung
    standard = None     # node.name des Standardgeräts
    for obj in json.loads(ausgabe or b"[]"):
        props = (obj.get("info") or {}).get("props") or {}
        if props.get("media.class") == "Audio/Source":
            name = props.get("node.name", "")
            quellen[name] = props.get("node.description") or name
        elif (obj.get("props") or {}).get("metadata.name") == "default":
            for eintrag in obj.get("metadata") or []:
                if eintrag.get("key") == "default.audio.source":
                    standard = (eintrag.get("value") or {}).get("name")

    standard_text = quellen.get(standard, "Standardgerät")
    if not suchbegriff:
        return None, standard_text, False
    s = suchbegriff.lower()
    for name, beschreibung in quellen.items():
        if s == name.lower() or s in beschreibung.lower() or s in name.lower():
            return name, beschreibung, False
    if ausweichen and quellen:
        log.warning("»%s« nicht gefunden, nehme Standardgerät %s", suchbegriff, standard_text)
        return None, standard_text, True
    raise GeraetFehler(f"Aufnahmegerät »{suchbegriff}« nicht gefunden. "
                       f"Verfügbar: {', '.join(quellen.values()) or 'keine'}")


def spitzenpegel_db(x: np.ndarray) -> float:
    """Höchster Ausschlag ohne Gleichanteil, in dBFS (−240 bei reiner Null)."""
    if len(x) == 0:
        return -240.0
    return float(_db(float(np.max(np.abs(x - x.mean())))))


# ---------------------------------------------------------------------------
# Aufnahme
# ---------------------------------------------------------------------------

class Aufnahme:
    """Eine laufende Aufnahme: pw-record schreibt rohes s16-Mono nach stdout,
    ein Lese-Task sammelt die Bytes ein.

    Zum Testen ohne Mikrofon: Umgebungsvariable DIKTAT_TEST_WAV auf eine
    Audiodatei setzen; dann spielt ffmpeg sie in Echtzeit statt pw-record ab.
    """

    def __init__(self, ziel: str | None, bei_daten=None, sammeln: bool = True):
        """bei_daten: wird mit jedem gelesenen Stück (bytes) aufgerufen.
        sammeln=False: nichts im Speicher behalten (Diktatmodus; die Daten
        gehen über bei_daten in Segmentierer und Sicherung)."""
        self.ziel = ziel
        self.bei_daten = bei_daten
        self.sammeln = sammeln
        self.puffer = bytearray()
        self.proc = None
        self.leser = None

    async def starte(self):
        test = os.environ.get("DIKTAT_TEST_WAV")
        if test:
            cmd = ["ffmpeg", "-v", "error", "-re", "-i", test,
                   "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"]
        else:
            cmd = ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1",
                   "--format", "s16"]
            if self.ziel:
                cmd += ["--target", self.ziel]
            cmd.append("-")
        log.info("Aufnahme: %s", " ".join(cmd))
        self.proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self.leser = asyncio.create_task(self._lies())

    async def _lies(self):
        while chunk := await self.proc.stdout.read(8192):
            if self.bei_daten:
                self.bei_daten(chunk)
            if self.sammeln:
                self.puffer += chunk

    def laeuft(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def fehlermeldung(self) -> str:
        """stderr des beendeten Aufnahmeprozesses (für Fehlermeldungen)."""
        if self.proc and self.proc.stderr:
            return (await self.proc.stderr.read()).decode(errors="replace").strip()
        return ""

    async def stoppe(self, nachlauf_s: float = 0.0) -> np.ndarray:
        """Aufnahme beenden und Samples als float32 in [-1, 1] liefern."""
        if nachlauf_s > 0 and self.laeuft():
            await asyncio.sleep(nachlauf_s)
        await self._beende()
        await self.leser
        n = len(self.puffer) // 2
        return np.frombuffer(bytes(self.puffer[: 2 * n]), dtype="<i2").astype(np.float32) / 32768

    async def verwerfe(self):
        await self._beende()
        self.leser.cancel()
        self.puffer.clear()

    async def _beende(self):
        if self.laeuft():
            # SIGINT wie Strg+C: pw-record beendet sich sauber.
            self.proc.send_signal(signal.SIGINT)
            try:
                await asyncio.wait_for(self.proc.wait(), 2)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
