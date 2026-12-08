#!/usr/bin/env python3
"""Stufe 0 – Modellvergleich für diktat.

Transkribiert alle Aufnahmen unter bench/aufnahmen/ mit jedem Kandidaten
und schreibt bench/ergebnisse.org.

Ablauf:
  1. Jede Aufnahme wird einmal pegelnormalisiert (für alle Modelle gleich)
     und als bench/cache/normalisiert/<name>.wav abgelegt.
  2. Jedes Modell läuft in einem eigenen Prozess (»Worker«), damit der
     Spitzen-RAM sauber pro Modell gemessen wird. Der Worker lädt das Modell
     einmal, macht einen Aufwärmlauf und erkennt dann alle Aufnahmen.
     Rohdaten landen in bench/cache/roh-<modell>.json.
  3. Aus den Rohdaten und den Referenztexten (aufnahme-NN.txt) entsteht der
     Bericht mit zwei Fehlerraten:
       - WER norm: kleingeschrieben, ohne Satzzeichen, Zahlen ausgeschrieben
       - WER roh:  mit Groß-/Kleinschreibung und Satzzeichen (als eigene Tokens)

Aufruf (mit dem venv):
  ~/.local/share/diktat/venv/bin/python bench/vergleich.py            # alles
  ~/.local/share/diktat/venv/bin/python bench/vergleich.py --nur-bericht
  ~/.local/share/diktat/venv/bin/python bench/vergleich.py --modelle parakeet
"""

import argparse
import json
import os
import re
import resource
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf

BENCH = Path(__file__).resolve().parent
AUFNAHMEN = BENCH / "aufnahmen"
CACHE = BENCH / "cache"
NORMALISIERT = CACHE / "normalisiert"
ERGEBNISSE = BENCH / "ergebnisse.org"

DATEN = Path.home() / ".local/share/diktat"
MODELLE = DATEN / "modelle"
WHISPER_CLI = DATEN / "whisper.cpp/build/bin/whisper-cli"

THREADS = 8  # 8 physische Kerne im Ryzen 7 PRO 8840U
RATE = 16000

KANDIDATEN = {
    "parakeet": "Parakeet TDT 0.6B v3 INT8 (onnx-asr)",
    "orukeet": "Orukeet r3 INT8 (sherpa-onnx)",
    "whisper": "Whisper large-v3-turbo q8_0 (whisper.cpp)",
}

# Geräte laut Jan: alles HyperX Cloud III (Eingang 125 %), außer 10b.
GERAET = {"10b": "ThinkPad-Mikrofon (100 %)"}
GERAET_STANDARD = "HyperX Cloud III (125 %)"


# ---------------------------------------------------------------------------
# Pegelnormalisierung
# ---------------------------------------------------------------------------

ZIEL_DBFS = -20.0      # Ziel-RMS der Sprachabschnitte
SPITZE_DBFS = -1.0     # Spitzen werden weich auf diesen Wert begrenzt
HOCHPASS_HZ = 60       # entfernt Gleichanteil und Trittschall


def db(x):
    return 20 * np.log10(max(x, 1e-12))


def normalisiere(quelle: Path, ziel: Path) -> dict:
    """Hochpass (ffmpeg) -> Verstärkung auf ZIEL_DBFS -> weicher Begrenzer."""
    roh = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(quelle),
         "-af", f"highpass=f={HOCHPASS_HZ}:poles=2",
         "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"],
        check=True, capture_output=True).stdout
    x = np.frombuffer(roh, dtype=np.float32).astype(np.float64)

    # Sprachpegel: RMS über 20-ms-Blöcke; als »Sprache« zählen Blöcke, die
    # höchstens 30 dB unter dem lautesten Bereich (95. Perzentil) liegen.
    n = RATE // 50
    bloecke = x[: len(x) // n * n].reshape(-1, n)
    rms = np.sqrt((bloecke ** 2).mean(axis=1))
    schwelle = np.percentile(rms, 95) * 10 ** (-30 / 20)
    sprache = rms[rms >= schwelle]
    sprach_rms = np.sqrt((sprache ** 2).mean())

    verstaerkung = 10 ** (ZIEL_DBFS / 20) / sprach_rms
    y = x * verstaerkung

    # Weicher Begrenzer: unterhalb des Knies linear, darüber tanh-Kurve,
    # die sich asymptotisch der Grenze nähert (keine harten Clips).
    grenze = 10 ** (SPITZE_DBFS / 20)
    knie = 0.5 * grenze
    a = np.abs(y)
    ueber = a > knie
    a[ueber] = knie + (grenze - knie) * np.tanh((a[ueber] - knie) / (grenze - knie))
    y = np.sign(y) * a

    ziel.parent.mkdir(parents=True, exist_ok=True)
    sf.write(ziel, y.astype(np.float32), RATE, subtype="PCM_16")
    return {
        "dauer": len(x) / RATE,
        "sprache_vorher_db": round(db(sprach_rms), 1),
        "verstaerkung_db": round(db(verstaerkung), 1),
        "begrenzt_anteil": round(float(ueber.mean()) * 100, 2),
    }


def aufnahmen():
    return sorted(AUFNAHMEN.glob("aufnahme-*.wav"))


def kennung(wav: Path) -> str:
    return wav.stem.removeprefix("aufnahme-")


# ---------------------------------------------------------------------------
# Worker: ein Modell, alle Aufnahmen
# ---------------------------------------------------------------------------

def lade_parakeet():
    import onnxruntime as ort
    import onnx_asr
    so = ort.SessionOptions()
    so.intra_op_num_threads = THREADS
    modell = onnx_asr.load_model(
        "nemo-parakeet-tdt-0.6b-v3", MODELLE / "parakeet-tdt-0.6b-v3-int8",
        quantization="int8", sess_options=so,
        providers=["CPUExecutionProvider"])

    def erkenne(wav: Path) -> str:
        samples, rate = sf.read(wav, dtype="float32")
        return modell.recognize(samples, sample_rate=rate)
    return erkenne


def lade_orukeet():
    import sherpa_onnx
    d = MODELLE / "sherpa-onnx-orukeet-v0.1.0-int8"
    rec = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(d / "encoder.int8.onnx"),
        decoder=str(d / "decoder.int8.onnx"),
        joiner=str(d / "joiner.int8.onnx"),
        tokens=str(d / "tokens.txt"),
        model_type="nemo_transducer", sample_rate=RATE, feature_dim=128,
        decoding_method="greedy_search", provider="cpu", num_threads=THREADS)

    def erkenne(wav: Path) -> str:
        samples, rate = sf.read(wav, dtype="float32")
        stream = rec.create_stream()
        stream.accept_waveform(rate, samples)
        rec.decode_stream(stream)
        return stream.result.text
    return erkenne


def lade_whisper():
    """whisper.cpp lädt das Modell bei jedem Aufruf neu. Als Rechenzeit zählt
    daher die von whisper.cpp gemeldete Gesamtzeit minus Ladezeit."""
    modell = MODELLE / "whisper/ggml-large-v3-turbo-q8_0.bin"
    zustand = {}

    def erkenne_mit_zeit(wav: Path):
        p = subprocess.run(
            [str(WHISPER_CLI), "-m", str(modell), "-f", str(wav), "-l", "de",
             "-t", str(THREADS), "-nt"],
            check=True, capture_output=True, text=True)
        laden = float(re.search(r"load time =\s*([\d.]+) ms", p.stderr).group(1))
        gesamt = float(re.search(r"total time =\s*([\d.]+) ms", p.stderr).group(1))
        zustand["laden"] = laden / 1000
        return " ".join(p.stdout.split()), (gesamt - laden) / 1000

    erkenne_mit_zeit.zustand = zustand
    return erkenne_mit_zeit


def worker(name: str):
    t0 = time.perf_counter()
    erkenne = {"parakeet": lade_parakeet, "orukeet": lade_orukeet,
               "whisper": lade_whisper}[name]()
    ladezeit = time.perf_counter() - t0

    dateien = sorted(NORMALISIERT.glob("aufnahme-*.wav"))
    erkenne(dateien[0])  # Aufwärmlauf, zählt nicht

    ergebnisse = {}
    for wav in dateien:
        t = time.perf_counter()
        r = erkenne(wav)
        dauer = time.perf_counter() - t
        if isinstance(r, tuple):   # whisper: eigene Zeitmessung ohne Laden
            text, dauer = r
        else:
            text = r
        ergebnisse[kennung(wav)] = {"text": text.strip(), "zeit": dauer}

    if name == "whisper":
        ladezeit = erkenne.zustand["laden"]

    # Spitzen-RAM: eigener Prozess bzw. (bei whisper) die Kindprozesse; in KiB.
    ram = max(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
              resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    if name == "whisper":
        ram = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    json.dump({"modell": name, "ladezeit": ladezeit, "ram_mib": ram / 1024,
               "threads": THREADS, "aufnahmen": ergebnisse},
              open(CACHE / f"roh-{name}.json", "w"), ensure_ascii=False, indent=1)


# ---------------------------------------------------------------------------
# Textnormalisierung und Fehlerraten
# ---------------------------------------------------------------------------

def _zahlwoerter():
    """Ordinalformen 1–100 mit Endungen -> Grundform (»neunzehnten« ->
    »neunzehnte«), damit »19.« und »neunzehnten« gleich zählen."""
    from num2words import num2words
    tabelle = {}
    for i in range(1, 101):
        basis = num2words(i, lang="de", to="ordinal")
        for endung in ("", "n", "r", "s", "m"):
            tabelle[basis + endung] = basis
    return tabelle


ORDINAL = None
MONATE = ("januar februar märz april mai juni juli august september oktober "
          "november dezember").split()


def norm_text(text: str) -> list[str]:
    from num2words import num2words
    global ORDINAL
    if ORDINAL is None:
        ORDINAL = _zahlwoerter()
    t = text.lower()
    # »19. November« -> Ordinalzahl; sonstige Zahlen -> Kardinalzahl
    t = re.sub(r"\b(\d+)\.(?=\s+(?:" + "|".join(MONATE) + r")\b)",
               lambda m: " " + num2words(int(m.group(1)), lang="de", to="ordinal") + " ", t)
    t = re.sub(r"\d+(?:[.,]\d+)?",
               lambda m: " " + num2words(float(m.group().replace(",", ".")) if
                                         re.search(r"[.,]", m.group()) else int(m.group()),
                                         lang="de") + " ", t)
    t = t.replace("-", " ")
    t = re.sub(r"[^\w\s]", " ", t)
    return [ORDINAL.get(w, w) for w in t.split()]


def roh_text(text: str) -> list[str]:
    """Groß-/Kleinschreibung bleibt, Satzzeichen werden eigene Tokens."""
    return re.findall(r"[\w-]+|[^\w\s]", text)


def fehler(ref_tokens, hyp_tokens):
    """(Fehler, Referenzlänge, Liste der Abweichungen) per jiwer."""
    import jiwer
    if not hyp_tokens:
        return len(ref_tokens), len(ref_tokens), ["(leer)"]
    out = jiwer.process_words(" ".join(ref_tokens), " ".join(hyp_tokens))
    r, h = out.references[0], out.hypotheses[0]
    diffs = []
    for a in out.alignments[0]:
        if a.type == "equal":
            continue
        alt = " ".join(r[a.ref_start_idx:a.ref_end_idx])
        neu = " ".join(h[a.hyp_start_idx:a.hyp_end_idx])
        diffs.append({"substitute": f"{alt} → {neu}", "delete": f"−{alt}",
                      "insert": f"+{neu}"}[a.type])
    return out.substitutions + out.deletions + out.insertions, len(r), diffs


# ---------------------------------------------------------------------------
# Bericht
# ---------------------------------------------------------------------------

def pct(e, n):
    return f"{100 * e / n:.1f} %" if n else "–"


def zelle(s: str) -> str:
    return s.replace("|", "¦")


def bericht(namen, meta):
    roh = {n: json.load(open(CACHE / f"roh-{n}.json")) for n in namen
           if (CACHE / f"roh-{n}.json").exists()}
    namen = list(roh)
    ids = [kennung(w) for w in aufnahmen()]
    refs = {i: (AUFNAHMEN / f"aufnahme-{i}.txt").read_text().strip()
            for i in ids if (AUFNAHMEN / f"aufnahme-{i}.txt").exists()}
    dauer = {i: meta[i]["dauer"] for i in ids}

    # Fehlerraten berechnen
    wer = {}  # (modell, id) -> dict
    for n in namen:
        for i in ids:
            hyp = roh[n]["aufnahmen"][i]["text"]
            en, ln, dn = fehler(norm_text(refs[i]), norm_text(hyp))
            er, lr, _ = fehler(roh_text(refs[i]), roh_text(hyp))
            wer[n, i] = {"en": en, "ln": ln, "dn": dn, "er": er, "lr": lr}

    def summe(n, auswahl, e, l):
        return pct(sum(wer[n, i][e] for i in auswahl), sum(wer[n, i][l] for i in auswahl))

    ohne_10b = [i for i in ids if i != "10b"]
    z = []
    z.append("#+TITLE: diktat – Stufe 0: Modellvergleich")
    z.append(f"#+DATE: {time.strftime('%Y-%m-%d %H:%M')}")
    z.append("#+STARTUP: showall")
    z.append("")
    z.append("Erzeugt von =bench/vergleich.py=. Rechner: Jupiter, Ryzen 7 PRO 8840U, "
             f"CPU only, {THREADS} Threads je Modell.")
    z.append("")
    z.append("* Übersicht")
    z.append("")
    z.append("- *WER norm*: kleingeschrieben, ohne Satzzeichen, Zahlen ausgeschrieben, "
             "Bindestriche als Leerzeichen.")
    z.append("- *WER roh*: mit Groß-/Kleinschreibung, Satzzeichen zählen als eigene Wörter.")
    z.append("- *Zeit*: reine Erkennungszeit über alle Aufnahmen (ohne Laden, nach Aufwärmlauf). "
             "*RTF* = Zeit / Audiodauer (kleiner ist schneller).")
    z.append("- *RAM*: Spitzenwert (max RSS) des Prozesses, der das Modell hält.")
    z.append("")
    z.append("| Modell | WER norm (alle) | WER norm (ohne 10b) | WER roh (alle) "
             "| Laden | Zeit gesamt | RTF | RAM Spitze |")
    z.append("|-")
    audio = sum(dauer.values())
    for n in namen:
        zeit = sum(a["zeit"] for a in roh[n]["aufnahmen"].values())
        z.append(f"| {KANDIDATEN[n]} | {summe(n, ids, 'en', 'ln')} "
                 f"| {summe(n, ohne_10b, 'en', 'ln')} | {summe(n, ids, 'er', 'lr')} "
                 f"| {roh[n]['ladezeit']:.1f} s | {zeit:.1f} s | {zeit / audio:.3f} "
                 f"| {roh[n]['ram_mib']:.0f} MiB |")
    z.append("")
    z.append(f"Audiodauer gesamt: {audio:.1f} s in {len(ids)} Aufnahmen.")
    z.append("")
    z.append("** WER norm je Aufnahme")
    z.append("")
    z.append("| Aufnahme | Dauer | " + " | ".join(n.capitalize() for n in namen) + " |")
    z.append("|-")
    for i in ids:
        z.append(f"| {i} | {dauer[i]:.1f} s | "
                 + " | ".join(pct(wer[n, i]["en"], wer[n, i]["ln"]) for n in namen) + " |")
    z.append("")
    z.append("** WER roh je Aufnahme")
    z.append("")
    z.append("| Aufnahme | " + " | ".join(n.capitalize() for n in namen) + " |")
    z.append("|-")
    for i in ids:
        z.append(f"| {i} | "
                 + " | ".join(pct(wer[n, i]["er"], wer[n, i]["lr"]) for n in namen) + " |")
    z.append("")
    z.append("** Aufnahmen und Pegelnormalisierung")
    z.append("")
    z.append(f"Hochpass {HOCHPASS_HZ} Hz (entfernt Gleichanteil), dann feste Verstärkung "
             f"auf {ZIEL_DBFS:.0f} dBFS Sprach-RMS, weicher Begrenzer bei {SPITZE_DBFS:.0f} dBFS. "
             "Alle Modelle bekommen dieselben normalisierten Dateien.")
    z.append("")
    z.append("| Aufnahme | Gerät | Dauer | Sprachpegel vorher | Verstärkung | Anteil begrenzt |")
    z.append("|-")
    for i in ids:
        m = meta[i]
        z.append(f"| {i} | {GERAET.get(i, GERAET_STANDARD)} | {m['dauer']:.1f} s "
                 f"| {m['sprache_vorher_db']} dBFS | +{m['verstaerkung_db']} dB "
                 f"| {m['begrenzt_anteil']} % |")
    z.append("")

    z.append("* Transkripte je Aufnahme")
    for i in ids:
        z.append("")
        z.append(f"** Aufnahme {i} ({dauer[i]:.1f} s, {GERAET.get(i, GERAET_STANDARD)})")
        z.append("")
        z.append("| Quelle | WER norm | WER roh | Zeit | Text |")
        z.append("|-")
        z.append(f"| Referenz | | | | {zelle(refs[i])} |")
        for n in namen:
            a = roh[n]["aufnahmen"][i]
            w = wer[n, i]
            z.append(f"| {n.capitalize()} | {pct(w['en'], w['ln'])} | {pct(w['er'], w['lr'])} "
                     f"| {a['zeit']:.2f} s | {zelle(a['text'])} |")
        z.append("")
        z.append("Abweichungen (normalisiert):")
        for n in namen:
            d = wer[n, i]["dn"]
            z.append(f"- {n.capitalize()}: " + ("keine" if not d else
                     "; ".join(f"={x}=" for x in d)))
    z.append("")
    ERGEBNISSE.write_text("\n".join(z))
    print(f"geschrieben: {ERGEBNISSE}")


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worker", choices=KANDIDATEN)
    ap.add_argument("--modelle", nargs="+", choices=KANDIDATEN, default=list(KANDIDATEN))
    ap.add_argument("--nur-bericht", action="store_true")
    args = ap.parse_args()

    if args.worker:
        worker(args.worker)
        return

    CACHE.mkdir(exist_ok=True)
    meta_datei = CACHE / "normalisierung.json"
    if args.nur_bericht and meta_datei.exists():
        meta = json.load(open(meta_datei))
    else:
        meta = {}
        for wav in aufnahmen():
            meta[kennung(wav)] = normalisiere(wav, NORMALISIERT / wav.name)
        json.dump(meta, open(meta_datei, "w"), indent=1)

    if not args.nur_bericht:
        for n in args.modelle:
            print(f"== {KANDIDATEN[n]}", flush=True)
            t = time.perf_counter()
            subprocess.run([sys.executable, __file__, "--worker", n], check=True)
            print(f"   fertig in {time.perf_counter() - t:.0f} s", flush=True)

    bericht(list(KANDIDATEN), meta)


if __name__ == "__main__":
    main()
