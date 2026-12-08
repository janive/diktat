"""diktatd – Dienst, der aufnimmt, erkennt und Text an Emacs schickt.

Start:   python -m diktatd [--socket PFAD]   (aus dem Repo-Verzeichnis)
Normal:  als systemd-User-Dienst, per Socket-Aktivierung (siehe systemd/).

Drei Arten von Sitzungen, immer nur eine gleichzeitig:

  ptt     start -> »aufnahme«; stop -> »erkenne«, ein »segment«, »fertig«.
  diktat  start -> »aufnahme«; währenddessen fortlaufend »segment« an jeder
          Sprechpause; stop -> »erkenne«, letzte Segmente, »fertig«.
  datei   datei -> »erkenne«, »segment« je Abschnitt, »fertig«.

Das Modell wird beim Start im Hintergrund geladen. Eine Aufnahme kann schon
beginnen, während es lädt; die Erkennung wartet dann darauf.
"""

import argparse
import asyncio
import logging
import os
import signal
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import audio, backends, konfig as konfig_modul, protokoll, sicherung, vad

log = logging.getLogger("diktatd")

MIN_DAUER_S = 0.3      # kürzere PTT-Aufnahmen (versehentlich doppelt gedrückt) ignorieren
STILLE_PRUEFEN_S = 3.0  # im Diktatmodus: nach so viel Audio auf Stille prüfen


class Dienst:
    def __init__(self, konfig: dict, socket_aktiviert: bool):
        self.konfig = konfig
        self.socket_aktiviert = socket_aktiviert
        self.zustand = "bereit"          # bereit | aufnahme | erkenne
        self.modus = None                # ptt | diktat | datei
        self.aufnahme: audio.Aufnahme | None = None
        self.besitzer = None             # Verbindung, die die Sitzung gestartet hat
        self.sitzung = 0                 # wird bei start/abbrechen erhöht
        self.erkenner: asyncio.Task | None = None       # Diktat/Datei: Warteschlange
        self.sicherung: sicherung.Sicherung | None = None
        self.letzte_aktivitaet = time.monotonic()
        self.beenden = asyncio.Event()
        # Ein einziger Arbeitsthread: Laden und Erkennen laufen nacheinander,
        # nie parallel (spart RAM, hält die Reihenfolge der Segmente).
        self.arbeiter = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")
        self.backend = asyncio.get_running_loop().run_in_executor(
            self.arbeiter, backends.lade, konfig)
        self.vad = None                  # Silero, beim ersten Diktat geladen

    # -- Verbindungen --------------------------------------------------------

    async def verbindung(self, reader, writer):
        log.info("Emacs verbunden")
        await self.sende(writer, "bereit", backend=self.konfig["dienst"]["backend"])
        try:
            while zeile := await reader.readline():
                self.letzte_aktivitaet = time.monotonic()
                try:
                    nachricht = protokoll.dekodiere(zeile)
                except protokoll.ProtokollFehler as e:
                    await self.sende(writer, "fehler", meldung=str(e))
                    continue
                await self.befehl(nachricht, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            log.info("Emacs getrennt")
            if writer is self.besitzer and self.zustand != "bereit":
                log.info("Besitzer weg, Sitzung wird abgebrochen")
                await self.abbrechen(None)
            if writer is self.besitzer:
                self.besitzer = None
            writer.close()

    async def sende(self, writer, event: str, **felder):
        if writer is None or writer.is_closing():
            return
        try:
            writer.write(protokoll.kodiere(event, **felder))
            await writer.drain()
        except ConnectionError:
            pass

    # -- Befehle -------------------------------------------------------------

    async def befehl(self, n: dict, writer):
        cmd = n["cmd"]
        log.info("Befehl: %s", cmd)
        if cmd == "status":
            await self.sende(writer, "status", zustand=self.zustand, modus=self.modus,
                             backend=self.konfig["dienst"]["backend"],
                             modell_geladen=self.backend.done(),
                             geraet=self.konfig["aufnahme"]["geraet"])
        elif cmd == "start":
            await self.starte(n.get("mode"), writer)
        elif cmd == "datei":
            await self.datei(n.get("pfad"), writer)
        elif cmd == "stop":
            if self.zustand != "aufnahme":
                await self.sende(writer, "fehler", meldung="Keine Aufnahme aktiv")
                return
            # Als eigener Task, damit »abbrechen« während der Erkennung
            # weiterhin gelesen wird.
            if self.modus == "ptt":
                asyncio.create_task(self.ptt_stoppen())
            else:
                asyncio.create_task(self.diktat_stoppen())
        elif cmd == "abbrechen":
            await self.abbrechen(writer)

    async def starte(self, modus, writer):
        if modus not in protokoll.MODI:
            await self.sende(writer, "fehler", meldung=f"Modus »{modus}« wird nicht unterstützt")
            return
        if self.zustand != "bereit":
            await self.sende(writer, "fehler", meldung="Es läuft bereits eine Sitzung")
            return
        ak = self.konfig["aufnahme"]
        try:
            ziel, beschreibung, ausgewichen = await audio.finde_geraet(ak["geraet"], ak["ausweichen"])
            if modus == "diktat":
                bei_daten = self.diktat_vorbereiten(writer)
                aufnahme = audio.Aufnahme(ziel, bei_daten=bei_daten, sammeln=False)
            else:
                aufnahme = audio.Aufnahme(ziel)
            await aufnahme.starte()
        except (audio.GeraetFehler, OSError) as e:
            log.error("Aufnahme nicht möglich: %s", e)
            self.diktat_aufraeumen()
            await self.sende(writer, "fehler", meldung=str(e))
            return
        self.sitzung += 1
        self.aufnahme, self.besitzer, self.zustand, self.modus = aufnahme, writer, "aufnahme", modus
        if modus == "diktat":
            self.erkenner = asyncio.create_task(self.erkenne_warteschlange(self.sitzung, writer))
        asyncio.create_task(self.ueberwache(aufnahme, self.sitzung))
        felder = {"modus": modus, "geraet": beschreibung}
        if ausgewichen:
            felder["hinweis"] = f"»{ak['geraet']}« nicht verfügbar, nehme {beschreibung}"
        await self.sende(writer, "aufnahme", **felder)

    async def ueberwache(self, aufnahme: audio.Aufnahme, sitzung: int):
        """Meldet, wenn pw-record von selbst mit Fehler endet (Gerät weg …)."""
        rc = await aufnahme.proc.wait()
        if rc != 0 and self.sitzung == sitzung and self.zustand == "aufnahme":
            meldung = await aufnahme.fehlermeldung() or f"Aufnahme beendet (Code {rc})"
            log.error("Aufnahme abgebrochen: %s", meldung)
            await self.sende(self.besitzer, "fehler", meldung=meldung)
            await self.abbrechen(None, melden=False)

    # -- Erkennen (gemeinsam) ------------------------------------------------

    def stumm(self, samples: np.ndarray) -> str | None:
        """Warntext, wenn die Aufnahme praktisch still ist, sonst None."""
        spitze = audio.spitzenpegel_db(samples)
        if spitze >= self.konfig["aufnahme"]["stille_dbfs"]:
            return None
        log.warning("Aufnahme stumm (Spitze %.0f dBFS)", spitze)
        grund = "nur Nullen" if spitze <= -200 else f"Spitze {spitze:.0f} dBFS"
        return f"Mikrofon liefert nur Stille ({grund}) – Headset aus oder stummgeschaltet?"

    async def erkenne(self, samples: np.ndarray, writer) -> str | None:
        """Normalisieren und im Arbeitsthread erkennen. None bei Fehler
        (die Meldung ist dann schon an Emacs gegangen)."""
        dauer = len(samples) / audio.RATE
        nk = self.konfig["normalisierung"]
        if nk["aktiv"]:
            samples, info = audio.normalisiere(
                samples, nk["hochpass_hz"], nk["ziel_dbfs"], nk["spitze_dbfs"],
                nk["max_verstaerkung_db"])
            log.info("Normalisierung: %s", info)
        try:
            backend = await self.backend
        except Exception as e:
            log.exception("Modell konnte nicht geladen werden")
            await self.sende(writer, "fehler", meldung=f"Modell nicht geladen: {e}")
            return None
        t = time.perf_counter()
        try:
            text = await asyncio.get_running_loop().run_in_executor(
                self.arbeiter, backend.erkenne, samples)
        except Exception as e:
            log.exception("Erkennung fehlgeschlagen")
            await self.sende(writer, "fehler", meldung=f"Erkennung fehlgeschlagen: {e}")
            return None
        log.info("erkannt: %.1f s Audio in %.2f s, %d Zeichen",
                 dauer, time.perf_counter() - t, len(text))
        return text

    # -- Push-to-Talk --------------------------------------------------------

    async def ptt_stoppen(self):
        sitzung, writer, aufnahme = self.sitzung, self.besitzer, self.aufnahme
        self.zustand, self.aufnahme = "erkenne", None
        await self.sende(writer, "erkenne")

        samples = await aufnahme.stoppe(self.konfig["aufnahme"]["nachlauf_ms"] / 1000)
        dauer = len(samples) / audio.RATE
        if self.sitzung != sitzung:
            return  # inzwischen abgebrochen
        try:
            if dauer < MIN_DAUER_S:
                log.info("Aufnahme zu kurz (%.2f s), nichts zu erkennen", dauer)
                return
            if warnung := self.stumm(samples):
                await self.sende(writer, "fehler", meldung=warnung)
                return
            text = await self.erkenne(samples, writer)
            if text and self.sitzung == sitzung:
                await self.sende(writer, "segment", nr=1, text=text)
        finally:
            if self.sitzung == sitzung:
                self.zustand, self.modus = "bereit", None
                await self.sende(writer, "fertig")
            self.letzte_aktivitaet = time.monotonic()

    # -- Fortlaufendes Diktat ------------------------------------------------

    def lade_vad(self) -> vad.SileroVad:
        if self.vad is None:
            self.vad = vad.SileroVad(self.konfig["diktat"]["vad_modell"])
        return self.vad

    def neuer_segmentierer(self) -> vad.Segmentierer:
        dk = self.konfig["diktat"]
        return vad.Segmentierer(
            self.lade_vad().neu(), schwelle=dk["schwelle"], stille_ms=dk["stille_ms"],
            vorlauf_ms=dk["vorlauf_ms"], max_s=dk["max_segment_s"],
            min_sprache_ms=dk["min_sprache_ms"])

    def diktat_vorbereiten(self, writer):
        """Segmentierer, Warteschlange und Sicherung anlegen. Gibt die
        Funktion zurück, die jedes Stück Audio von pw-record bekommt."""
        segmentierer = self.neuer_segmentierer()
        self.warteschlange = asyncio.Queue()
        sk = self.konfig["sicherung"]
        if sk["aktiv"]:
            basis = Path(sk["ordner"])
            sicherung.aufraeumen(basis, sk["tage"])
            self.sicherung = sicherung.Sicherung(basis)
        rest = b""
        gesamt = 0
        spitze = -240.0
        stille_geprueft = False
        warteschlange, gesicherung = self.warteschlange, self.sicherung

        def bei_daten(daten: bytes):
            nonlocal rest, gesamt, spitze, stille_geprueft
            if gesicherung:
                gesicherung.audio(daten)
            daten = rest + daten
            n = len(daten) // 2 * 2
            rest = daten[n:]
            samples = np.frombuffer(daten[:n], dtype="<i2").astype(np.float32) / 32768
            gesamt += len(samples)
            if not stille_geprueft:
                spitze = max(spitze, audio.spitzenpegel_db(samples))
                if gesamt >= STILLE_PRUEFEN_S * audio.RATE:
                    stille_geprueft = True
                    if spitze < self.konfig["aufnahme"]["stille_dbfs"]:
                        log.warning("Diktat: Mikrofon stumm (Spitze %.0f dBFS)", spitze)
                        asyncio.create_task(self.sende(writer, "hinweis", meldung=(
                            "Mikrofon liefert nur Stille – Headset aus oder stummgeschaltet?")))
            for segment in segmentierer.fuettere(samples):
                log.info("Segment: %.1f s", len(segment) / audio.RATE)
                warteschlange.put_nowait(segment)

        bei_daten.segmentierer = segmentierer
        return bei_daten

    def diktat_aufraeumen(self):
        if self.sicherung:
            self.sicherung.schliessen()
            self.sicherung = None

    async def erkenne_warteschlange(self, sitzung: int, writer):
        """Segmente der Reihe nach erkennen und senden, bis None kommt."""
        nr = 0
        warteschlange, gesicherung = self.warteschlange, self.sicherung
        while (segment := await warteschlange.get()) is not None:
            text = await self.erkenne(segment, writer)
            if self.sitzung != sitzung:
                return
            if text:
                nr += 1
                await self.sende(writer, "segment", nr=nr, text=text)
                if gesicherung:
                    gesicherung.segment(text)

    async def diktat_stoppen(self):
        sitzung, writer, aufnahme = self.sitzung, self.besitzer, self.aufnahme
        self.zustand, self.aufnahme = "erkenne", None
        await self.sende(writer, "erkenne")
        await aufnahme.stoppe(self.konfig["aufnahme"]["nachlauf_ms"] / 1000)
        if self.sitzung != sitzung:
            return
        letztes = aufnahme.bei_daten.segmentierer.ende()
        if letztes is not None:
            self.warteschlange.put_nowait(letztes)
        self.warteschlange.put_nowait(None)
        try:
            await self.erkenner
        except asyncio.CancelledError:
            return
        if self.sitzung == sitzung:
            if self.sicherung:
                log.info("Sicherung abgeschlossen: %s", self.sicherung.ordner)
            self.diktat_aufraeumen()
            self.zustand, self.modus, self.erkenner = "bereit", None, None
            self.letzte_aktivitaet = time.monotonic()
            await self.sende(writer, "fertig")

    # -- Datei transkribieren ------------------------------------------------

    async def datei(self, pfad, writer):
        if self.zustand != "bereit":
            await self.sende(writer, "fehler", meldung="Es läuft bereits eine Sitzung")
            return
        if not pfad or not Path(pfad).expanduser().is_file():
            await self.sende(writer, "fehler", meldung=f"Datei nicht gefunden: {pfad}")
            return
        self.sitzung += 1
        sitzung = self.sitzung
        self.zustand, self.modus, self.besitzer = "erkenne", "datei", writer
        await self.sende(writer, "erkenne")
        try:
            # ffmpeg liest fast jedes Format und rechnet auf 16 kHz mono um.
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-v", "error", "-i", str(Path(pfad).expanduser()),
                "-f", "f32le", "-ac", "1", "-ar", str(audio.RATE), "-",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            roh, fehler = await proc.communicate()
            if proc.returncode != 0:
                raise OSError(fehler.decode(errors="replace").strip() or "ffmpeg-Fehler")
            samples = np.frombuffer(roh, dtype=np.float32)
            log.info("Datei %s: %.1f s", pfad, len(samples) / audio.RATE)
            # Segmentieren im eigenen Thread: bei langen Dateien dauert der
            # VAD einige Sekunden, der Dienst soll so lange erreichbar bleiben.
            segmentierer = self.neuer_segmentierer()

            def schneiden():
                teile = segmentierer.fuettere(samples)
                letztes = segmentierer.ende()
                return teile + ([letztes] if letztes is not None else [])

            segmente = await asyncio.to_thread(schneiden)
        except OSError as e:
            log.error("Datei nicht lesbar: %s", e)
            if self.sitzung == sitzung:
                self.zustand, self.modus = "bereit", None
                await self.sende(writer, "fehler", meldung=f"Datei nicht lesbar: {e}")
                await self.sende(writer, "fertig")
            return
        if self.sitzung != sitzung:
            return
        self.warteschlange = asyncio.Queue()
        for s in segmente:
            self.warteschlange.put_nowait(s)
        self.warteschlange.put_nowait(None)
        self.erkenner = asyncio.create_task(self.erkenne_warteschlange(sitzung, writer))
        try:
            await self.erkenner
        except asyncio.CancelledError:
            return
        if self.sitzung == sitzung:
            self.zustand, self.modus, self.erkenner = "bereit", None, None
            self.letzte_aktivitaet = time.monotonic()
            await self.sende(writer, "fertig")

    # -- Abbrechen -----------------------------------------------------------

    async def abbrechen(self, writer, melden: bool = True):
        # Erst den Zustand umstellen, dann die Aufnahme beenden – sonst hält
        # ueberwache() das Ende von pw-record für einen Fehler.
        # Eine laufende Erkennung lässt sich nicht unterbrechen; ihr Ergebnis
        # wird verworfen, weil die Sitzungsnummer nicht mehr passt.
        aufnahme = self.aufnahme if self.zustand == "aufnahme" else None
        erkenner = self.erkenner
        self.sitzung += 1
        self.zustand, self.modus, self.aufnahme, self.erkenner = "bereit", None, None, None
        if aufnahme:
            await aufnahme.verwerfe()
        if erkenner:
            erkenner.cancel()
        self.diktat_aufraeumen()   # die Sicherung bleibt erhalten
        if melden:
            await self.sende(writer or self.besitzer, "abgebrochen")

    # -- Leerlauf ------------------------------------------------------------

    async def leerlauf_waechter(self):
        """Bei Socket-Aktivierung nach Leerlauf beenden; systemd startet den
        Dienst beim nächsten Verbindungsversuch neu."""
        grenze = self.konfig["dienst"]["leerlauf_min"] * 60
        if not self.socket_aktiviert or grenze <= 0:
            return
        while True:
            await asyncio.sleep(30)
            if self.zustand == "bereit" and time.monotonic() - self.letzte_aktivitaet > grenze:
                log.info("%d min Leerlauf, Dienst beendet sich", grenze // 60)
                self.beenden.set()
                return


def oeffne_socket(pfad: Path) -> tuple[socket.socket, bool]:
    """Socket von systemd übernehmen (fd 3) oder selbst anlegen (Rechte 0600)."""
    if os.environ.get("LISTEN_PID") == str(os.getpid()) and int(os.environ.get("LISTEN_FDS", 0)) >= 1:
        log.info("Socket von systemd übernommen")
        return socket.socket(fileno=3), True
    if pfad.exists():
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.connect(str(pfad))
            sys.exit(f"diktatd läuft bereits ({pfad})")
        except ConnectionRefusedError:
            pfad.unlink()  # Überbleibsel eines abgestürzten Laufs
        finally:
            probe.close()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    alte_umask = os.umask(0o177)  # Socket entsteht direkt mit 0600
    try:
        sock.bind(str(pfad))
    finally:
        os.umask(alte_umask)
    sock.listen()
    log.info("lausche auf %s", pfad)
    return sock, False


async def main_async(args):
    konfig = konfig_modul.lade()
    sock, aktiviert = oeffne_socket(args.socket)
    dienst = Dienst(konfig, aktiviert)
    # cleanup_socket: Python ≥ 3.13 löscht die Socket-Datei beim Schließen.
    # Gehört der Socket systemd, darf er bleiben – sonst wäre der Dienst nach
    # dem ersten Beenden (Leerlauf, Neustart) nicht mehr erreichbar.
    server = await asyncio.start_unix_server(dienst.verbindung, sock=sock,
                                             cleanup_socket=not aktiviert)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, dienst.beenden.set)
    asyncio.create_task(dienst.leerlauf_waechter())
    log.info("bereit (Backend %s, Gerät »%s«)", konfig["dienst"]["backend"],
             konfig["aufnahme"]["geraet"] or "Standard")

    await dienst.beenden.wait()
    if dienst.zustand != "bereit":
        await dienst.abbrechen(None, melden=False)
    server.close()
    if not aktiviert:
        args.socket.unlink(missing_ok=True)
    dienst.arbeiter.shutdown(wait=False, cancel_futures=True)


def main():
    laufzeit = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    ap = argparse.ArgumentParser(prog="diktatd")
    ap.add_argument("--socket", type=Path, default=laufzeit / "diktat.sock")
    args = ap.parse_args()
    # Unter systemd landet stderr im Journal; Zeitstempel setzt journald selbst.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(main_async(args))
    # Ein evtl. noch ladender Modell-Thread soll das Beenden nicht aufhalten.
    os._exit(0)


if __name__ == "__main__":
    main()
