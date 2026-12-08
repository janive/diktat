"""diktatd – Dienst, der aufnimmt, erkennt und Text an Emacs schickt.

Start:   python -m diktatd [--socket PFAD]   (aus dem Repo-Verzeichnis)
Normal:  als systemd-User-Dienst, per Socket-Aktivierung (siehe systemd/).

Ablauf einer Push-to-Talk-Sitzung:
  start -> »aufnahme«; stop -> »erkenne«, »segment«, »fertig«.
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

from . import audio, backends, konfig as konfig_modul, protokoll

log = logging.getLogger("diktatd")

MIN_DAUER_S = 0.3  # kürzere Aufnahmen (versehentlich doppelt gedrückt) ignorieren


class Dienst:
    def __init__(self, konfig: dict, socket_aktiviert: bool):
        self.konfig = konfig
        self.socket_aktiviert = socket_aktiviert
        self.zustand = "bereit"          # bereit | aufnahme | erkenne
        self.aufnahme: audio.Aufnahme | None = None
        self.besitzer = None             # Verbindung, die die Sitzung gestartet hat
        self.sitzung = 0                 # wird bei start/abbrechen erhöht
        self.letzte_aktivitaet = time.monotonic()
        self.beenden = asyncio.Event()
        # Ein einziger Arbeitsthread: Laden und Erkennen laufen nacheinander,
        # nie parallel (spart RAM, hält die Reihenfolge).
        self.arbeiter = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")
        self.backend = asyncio.get_running_loop().run_in_executor(
            self.arbeiter, backends.lade, konfig)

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
            if writer is self.besitzer and self.zustand == "aufnahme":
                log.info("Besitzer weg, Aufnahme wird verworfen")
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
            await self.sende(writer, "status", zustand=self.zustand,
                             backend=self.konfig["dienst"]["backend"],
                             modell_geladen=self.backend.done(),
                             geraet=self.konfig["aufnahme"]["geraet"])
        elif cmd == "start":
            await self.starte(n.get("mode"), writer)
        elif cmd == "stop":
            if self.zustand != "aufnahme":
                await self.sende(writer, "fehler", meldung="Keine Aufnahme aktiv")
                return
            # Als eigener Task, damit »abbrechen« während der Erkennung
            # weiterhin gelesen wird.
            asyncio.create_task(self.stoppe_und_erkenne())
        elif cmd == "abbrechen":
            await self.abbrechen(writer)

    async def starte(self, modus, writer):
        if modus not in protokoll.MODI:
            await self.sende(writer, "fehler", meldung=f"Modus »{modus}« wird nicht unterstützt")
            return
        if self.zustand != "bereit":
            await self.sende(writer, "fehler", meldung="Es läuft bereits eine Sitzung")
            return
        try:
            ak = self.konfig["aufnahme"]
            ziel, beschreibung, ausgewichen = await audio.finde_geraet(ak["geraet"], ak["ausweichen"])
            aufnahme = audio.Aufnahme(ziel)
            await aufnahme.starte()
        except (audio.GeraetFehler, OSError) as e:
            log.error("Aufnahme nicht möglich: %s", e)
            await self.sende(writer, "fehler", meldung=str(e))
            return
        self.sitzung += 1
        self.aufnahme, self.besitzer, self.zustand = aufnahme, writer, "aufnahme"
        asyncio.create_task(self.ueberwache(aufnahme, self.sitzung))
        felder = {"geraet": beschreibung}
        if ausgewichen:
            felder["hinweis"] = f"»{ak['geraet']}« nicht verfügbar, nehme {beschreibung}"
        await self.sende(writer, "aufnahme", **felder)

    async def ueberwache(self, aufnahme: audio.Aufnahme, sitzung: int):
        """Meldet, wenn pw-record von selbst mit Fehler endet (Gerät weg …)."""
        rc = await aufnahme.proc.wait()
        if rc != 0 and self.sitzung == sitzung and self.zustand == "aufnahme":
            meldung = await aufnahme.fehlermeldung() or f"Aufnahme beendet (Code {rc})"
            log.error("Aufnahme abgebrochen: %s", meldung)
            self.zustand, self.aufnahme = "bereit", None
            await self.sende(self.besitzer, "fehler", meldung=meldung)

    async def stoppe_und_erkenne(self):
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
            spitze = audio.spitzenpegel_db(samples)
            if spitze < self.konfig["aufnahme"]["stille_dbfs"]:
                log.warning("Aufnahme stumm (Spitze %.0f dBFS), keine Erkennung", spitze)
                grund = ("nur Nullen" if spitze <= -200 else f"Spitze {spitze:.0f} dBFS")
                await self.sende(writer, "fehler", meldung=(
                    f"Mikrofon liefert nur Stille ({grund}) – Headset aus oder stummgeschaltet?"))
                return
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
                return
            t = time.perf_counter()
            loop = asyncio.get_running_loop()
            try:
                text = await loop.run_in_executor(self.arbeiter, backend.erkenne, samples)
            except Exception as e:
                log.exception("Erkennung fehlgeschlagen")
                await self.sende(writer, "fehler", meldung=f"Erkennung fehlgeschlagen: {e}")
                return
            log.info("erkannt: %.1f s Audio in %.2f s, %d Zeichen",
                     dauer, time.perf_counter() - t, len(text))
            if self.sitzung != sitzung:
                return
            if text:
                await self.sende(writer, "segment", nr=1, text=text)
        finally:
            if self.sitzung == sitzung:
                self.zustand = "bereit"
                await self.sende(writer, "fertig")
            self.letzte_aktivitaet = time.monotonic()

    async def abbrechen(self, writer):
        # Erst den Zustand umstellen, dann die Aufnahme beenden – sonst hält
        # ueberwache() das Ende von pw-record für einen Fehler.
        # Eine laufende Erkennung lässt sich nicht unterbrechen; ihr Ergebnis
        # wird verworfen, weil die Sitzungsnummer nicht mehr passt.
        aufnahme = self.aufnahme if self.zustand == "aufnahme" else None
        self.sitzung += 1
        self.zustand, self.aufnahme = "bereit", None
        if aufnahme:
            await aufnahme.verwerfe()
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
    server = await asyncio.start_unix_server(dienst.verbindung, sock=sock)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, dienst.beenden.set)
    asyncio.create_task(dienst.leerlauf_waechter())
    log.info("bereit (Backend %s, Gerät »%s«)", konfig["dienst"]["backend"],
             konfig["aufnahme"]["geraet"] or "Standard")

    await dienst.beenden.wait()
    if dienst.aufnahme:
        await dienst.aufnahme.verwerfe()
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
