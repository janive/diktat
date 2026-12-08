#!/usr/bin/env bash
# install.sh – richtet diktatd ein: venv, Python-Pakete, Modell, systemd-Units.
#
#   ./install.sh                 Parakeet (Standard)
#   ./install.sh --mit-whisper   zusätzlich whisper.cpp bauen + Whisper-Modell
#   ./install.sh --mit-bench     zusätzlich alles für bench/vergleich.py
#                                (Whisper, Orukeet, jiwer, num2words, sherpa-onnx)
#
# Mehrfaches Ausführen ist unbedenklich: Vorhandenes wird geprüft, nicht neu
# geladen. Systempakete (einmalig, mit sudo):
#   sudo apt install python3-venv pipewire-bin ffmpeg
#   für --mit-whisper/--mit-bench zusätzlich: cmake g++ git

set -euo pipefail

REPO=$(cd "$(dirname "$0")" && pwd)
DATEN=${XDG_DATA_HOME:-$HOME/.local/share}/diktat
VENV=$DATEN/venv
MODELLE=$DATEN/modelle
KONFIG=${XDG_CONFIG_HOME:-$HOME/.config}/diktat
UNITS=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user

# Feste Versionen der Downloads (Hugging-Face-Commits bzw. Git-Commit).
PARAKEET_REV=8f23f0c03c8761650bdb5b40aaf3e40d2c15f1ce
WHISPER_REV=5359861c739e955e79d9a303bcbc70fb988958b1
WHISPER_CPP_REV=45acbbae461c975622bdb6093176b6ddabd1b9ff
ORUKEET_REV=55a984d46f68323301837194ce647c702f55facc
SILERO_REV=3f6fc3744b9720716e2db68232fedb082c5d03dc

MIT_WHISPER=0
MIT_BENCH=0
for arg in "$@"; do
    case $arg in
        --mit-whisper) MIT_WHISPER=1 ;;
        --mit-bench) MIT_WHISPER=1; MIT_BENCH=1 ;;
        -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
        *) echo "unbekannte Option: $arg" >&2; exit 1 ;;
    esac
done

schritt() { printf '\n== %s\n' "$*"; }

# lade URL ZIEL SHA256 – lädt nur, wenn die Datei fehlt oder nicht passt.
lade() {
    local url=$1 ziel=$2 sha=$3
    if [[ -f $ziel ]] && echo "$sha  $ziel" | sha256sum --quiet -c 2>/dev/null; then
        echo "   vorhanden: $(basename "$ziel")"
        return
    fi
    echo "   lade $(basename "$ziel") …"
    mkdir -p "$(dirname "$ziel")"
    curl -fL --progress-bar -o "$ziel.part" "$url"
    echo "$sha  $ziel.part" | sha256sum --quiet -c
    mv "$ziel.part" "$ziel"
}

schritt "Voraussetzungen prüfen"
fehlt=()
for prog in python3 pw-record pw-dump ffmpeg curl sha256sum systemctl; do
    command -v "$prog" >/dev/null || fehlt+=("$prog")
done
if (( MIT_WHISPER )); then
    for prog in cmake g++ git; do command -v "$prog" >/dev/null || fehlt+=("$prog"); done
fi
if (( ${#fehlt[@]} )); then
    echo "Fehlende Programme: ${fehlt[*]}" >&2
    exit 1
fi
python3 -c 'import ensurepip' 2>/dev/null || { echo "python3-venv fehlt (sudo apt install python3-venv)" >&2; exit 1; }

schritt "Python-venv unter $VENV"
[[ -x $VENV/bin/python ]] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -r "$REPO/requirements.txt"
(( MIT_BENCH )) && "$VENV/bin/pip" install -q -r "$REPO/bench/requirements.txt"

schritt "Modell Parakeet TDT 0.6B v3 INT8 (ca. 670 MB)"
P=https://huggingface.co/istupakov/parakeet-tdt-0.6b-v3-onnx/resolve/$PARAKEET_REV
Z=$MODELLE/parakeet-tdt-0.6b-v3-int8
lade "$P/config.json"                   "$Z/config.json"                   666903c76b9798caf2c210afd4f6cd60b08a8dbf9800ec8d7a3bc0d2148ac466
lade "$P/vocab.txt"                     "$Z/vocab.txt"                     d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d
lade "$P/nemo128.onnx"                  "$Z/nemo128.onnx"                  a9fde1486ebfcc08f328d75ad4610c67835fea58c73ba57e3209a6f6cf019e9f
lade "$P/decoder_joint-model.int8.onnx" "$Z/decoder_joint-model.int8.onnx" eea7483ee3d1a30375daedc8ed83e3960c91b098812127a0d99d1c8977667a70
lade "$P/encoder-model.int8.onnx"       "$Z/encoder-model.int8.onnx"       6139d2fa7e1b086097b277c7149725edbab89cc7c7ae64b23c741be4055aff09

schritt "Silero-VAD für das fortlaufende Diktat (2 MB)"
lade "https://huggingface.co/istupakov/silero-vad-onnx/resolve/$SILERO_REV/silero_vad.onnx" \
     "$MODELLE/silero-vad/silero_vad.onnx" \
     f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31

if (( MIT_WHISPER )); then
    schritt "whisper.cpp bauen und Modell Whisper large-v3-turbo q8_0 (ca. 870 MB)"
    W=$DATEN/whisper.cpp
    if [[ ! -d $W/.git ]]; then
        git clone -q https://github.com/ggml-org/whisper.cpp.git "$W"
    fi
    if [[ $(git -C "$W" rev-parse HEAD) != "$WHISPER_CPP_REV" || ! -x $W/build/bin/whisper-cli ]]; then
        git -C "$W" fetch -q --depth 1 origin "$WHISPER_CPP_REV"
        git -C "$W" checkout -q "$WHISPER_CPP_REV"
        cmake -S "$W" -B "$W/build" -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=ON \
              -DWHISPER_BUILD_TESTS=OFF >/dev/null
        cmake --build "$W/build" -j "$(nproc)" --config Release >/dev/null
    fi
    lade "https://huggingface.co/ggerganov/whisper.cpp/resolve/$WHISPER_REV/ggml-large-v3-turbo-q8_0.bin" \
         "$MODELLE/whisper/ggml-large-v3-turbo-q8_0.bin" \
         317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1
fi

if (( MIT_BENCH )); then
    schritt "Modell Orukeet r3 INT8 für den Benchmark (ca. 490 MB)"
    O=$MODELLE/sherpa-onnx-orukeet-v0.1.0-int8
    if [[ ! -f $O/encoder.int8.onnx ]]; then
        A=$MODELLE/orukeet.tar.bz2
        lade "https://huggingface.co/oruk/orukeet/resolve/$ORUKEET_REV/onnx/sherpa-onnx-orukeet-v0.1.0-int8.tar.bz2" \
             "$A" f9191f30178cc9122ce2f023bf9fefafc822028307b0efa4caff645ba3fe8d0a
        if tar -tjf "$A" | grep -qv '^sherpa-onnx-orukeet-v0.1.0-int8/'; then
            echo "Archiv enthält unerwartete Pfade, Abbruch" >&2; exit 1
        fi
        tar -xjf "$A" -C "$MODELLE" && rm "$A"
    else
        echo "   vorhanden"
    fi
fi

schritt "Konfiguration"
mkdir -p "$KONFIG"
if [[ -f $KONFIG/config.toml ]]; then
    echo "   $KONFIG/config.toml existiert, bleibt unverändert"
else
    cp "$REPO/config.example.toml" "$KONFIG/config.toml"
    echo "   angelegt: $KONFIG/config.toml"
fi
# -L: auch ein Link (z. B. in einen synchronisierten Ordner) bleibt
# unangetastet, selbst wenn sein Ziel gerade fehlt.
if [[ -e $KONFIG/korrekturen.org || -L $KONFIG/korrekturen.org ]]; then
    echo "   $KONFIG/korrekturen.org existiert, bleibt unverändert"
else
    cp "$REPO/korrekturen.example.org" "$KONFIG/korrekturen.org"
    echo "   angelegt: $KONFIG/korrekturen.org (Korrekturliste für diktat.el)"
fi

schritt "systemd-User-Units"
mkdir -p "$UNITS"
cp "$REPO/systemd/diktatd.socket" "$UNITS/"
sed -e "s|@REPO@|$REPO|g" -e "s|@VENV@|$VENV|g" "$REPO/systemd/diktatd.service" > "$UNITS/diktatd.service"
systemctl --user daemon-reload
systemctl --user enable --now diktatd.socket
# Läuft der Dienst schon, mit dem neuen Stand neu starten.
systemctl --user try-restart diktatd.service

schritt "Fertig"
echo "Socket: ${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/diktat.sock"
echo "Test:   systemctl --user start diktatd && journalctl --user -u diktatd -n 20"
