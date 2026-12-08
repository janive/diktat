;;; diktat.el --- Lokales Diktieren mit diktatd  -*- lexical-binding: t; -*-

;; Autor: Jan Iversen
;; Version: 0.1
;; Package-Requires: ((emacs "30.1"))
;; Keywords: convenience, multimedia

;;; Commentary:

;; diktat.el ist die Emacs-Seite eines vollständig lokalen Diktiersystems.
;; Die eigentliche Arbeit (Aufnahme, Spracherkennung) erledigt der Dienst
;; diktatd, der als systemd-User-Dienst läuft.  Emacs schickt ihm über einen
;; Unix-Socket kurze Befehle und bekommt fertigen Text zurück.
;;
;; Das Protokoll ist bewusst einfach: jede Nachricht ist ein JSON-Objekt in
;; einer Zeile.
;;
;;   Emacs -> Dienst:  {"cmd": "start", "mode": "ptt"}     (oder "diktat")
;;                     {"cmd": "datei", "pfad": "…"}       {"cmd": "stop"}
;;                     {"cmd": "abbrechen"}                {"cmd": "status"}
;;   Dienst -> Emacs:  {"event": "aufnahme", "modus": "…"}  {"event": "erkenne"}
;;                     {"event": "segment", "nr": 1, "text": "…"}
;;                     {"event": "fertig"}    {"event": "abgebrochen"}
;;                     {"event": "hinweis", "meldung": "…"}
;;                     {"event": "fehler", "meldung": "…"}
;;
;; Befehle:
;;
;;   `diktat-ptt-toggle'  Push-to-Talk: erster Aufruf startet die Aufnahme,
;;                        zweiter stoppt sie.  Der Text erscheint dort, wo
;;                        der Cursor beim Start stand – auch wenn man
;;                        inzwischen woanders ist.
;;   `diktat-toggle'      Fortlaufendes Diktat ein/aus: Der Text erscheint
;;                        abschnittsweise an jeder Sprechpause, während man
;;                        weiterspricht.
;;   `diktat-stop'        Laufende Aufnahme beenden (beide Modi).
;;   `diktat-abbrechen'   Aufnahme verwerfen; noch nicht eingefügter Text
;;                        entfällt.
;;   `diktat-datei-transkribieren'
;;                        Audiodatei erkennen lassen, Text an Point einfügen.
;;   `diktat-status'      Zustand des Dienstes anzeigen.
;;
;; Einrichtung (siehe README.org):
;;
;;   (add-to-list 'load-path "~/git/diktat")
;;   (require 'diktat)
;;   (diktat-mode 1)                                 ; Anzeige in der Mode-Line
;;   (keymap-global-set "C-c D" diktat-befehle-map)  ; C-c D p, C-c D d, …

;;; Code:

(require 'json)

;; Nur zum Ausrichten der Korrekturtabelle, wenn Org ohnehin geladen ist.
(declare-function org-table-align "org-table" ())

;;;; Einstellungen

(defgroup diktat nil
  "Lokales Diktieren mit dem Dienst diktatd."
  :group 'convenience
  :prefix "diktat-")

(defcustom diktat-socket
  (expand-file-name "diktat.sock"
                    (or (getenv "XDG_RUNTIME_DIR")
                        (format "/run/user/%d" (user-uid))))
  "Pfad zum Unix-Socket von diktatd."
  :type 'file)

(defcustom diktat-sicherung-ordner
  (expand-file-name "diktat" (or (getenv "XDG_CACHE_HOME") "~/.cache"))
  "Ordner mit den Sicherungen des Diktatmodus.
`diktat-datei-transkribieren' schlägt ihn als Startordner vor, damit
sich eine gesicherte Aufnahme leicht neu erkennen lässt."
  :type 'directory)

(defcustom diktat-text-functions '(diktat-korrigieren diktat-formatieren)
  "Funktionen, die erkannten Text vor dem Einfügen bearbeiten.
Jede Funktion bekommt einen String und gibt einen String zurück.  Sie
werden der Reihe nach angewendet; das Ergebnis der einen ist die
Eingabe der nächsten.  Vorgabe: erst die Korrekturliste
\(`diktat-korrigieren'), dann gesprochene Formatierung wie »neuer
Absatz« (`diktat-formatieren').  Eigene Funktionen anhängen mit:

  (add-hook \\='diktat-text-functions #\\='meine-funktion 90)"
  :type 'hook)

(defcustom diktat-korrekturen-datei
  (expand-file-name "diktat/korrekturen.org"
                    (or (getenv "XDG_CONFIG_HOME") "~/.config"))
  "Org-Datei mit der Korrekturliste (Tabelle »falsch | richtig«).
Jede Zeile ersetzt einen Begriff, den die Spracherkennung immer wieder
falsch schreibt.  Siehe `diktat-korrigieren'."
  :type 'file)

(defcustom diktat-formatierung-befehle
  '(("neuer Absatz" . "\n\n")
    ("neue Zeile" . "\n"))
  "Gesprochene Befehle und der Text, durch den sie ersetzt werden.
Groß-/Kleinschreibung und ein Satzzeichen direkt dahinter (die
Erkennung setzt oft einen Punkt) spielen keine Rolle."
  :type '(alist :key-type string :value-type string))

;;;; Interner Zustand

;; Diese Variablen beschreiben genau eine laufende Sitzung.  Weil es immer
;; nur eine Aufnahme gleichzeitig gibt, reichen globale Variablen.

(defvar diktat--prozess nil
  "Die Netzwerkverbindung zu diktatd (ein Emacs-Prozessobjekt) oder nil.")

(defvar diktat--zustand nil
  "Zustand der aktuellen Sitzung.
nil       – keine Sitzung
`startet' – Start gesendet, Bestätigung steht noch aus
`aufnahme'– Dienst nimmt auf
`erkenne' – Aufnahme beendet, Dienst erkennt den Text")

(defvar diktat--modus nil
  "Art der aktuellen Sitzung: `ptt', `diktat' oder `datei'.")

(defvar diktat--marker nil
  "Marker an der Stelle, an der der erkannte Text eingefügt wird.
Ein Marker ist eine Position, die beim Einfügen oder Löschen von Text
davor automatisch mitwandert.  So landet der Text an der richtigen
Stelle, auch wenn der Puffer sich während der Aufnahme ändert.")

(defvar diktat--rest ""
  "Noch unvollständige Zeile aus dem Datenstrom des Dienstes.
Ein Prozessfilter bekommt die Daten in beliebigen Stücken; eine
JSON-Nachricht kann daher über zwei Aufrufe verteilt ankommen.")

;;;; Verbindung

(defun diktat--verbinden ()
  "Verbindung zu diktatd herstellen, falls noch keine besteht.
Gibt das Prozessobjekt zurück.  Ist der Dienst nicht erreichbar, gibt es
eine verständliche Fehlermeldung."
  (unless (process-live-p diktat--prozess)
    (setq diktat--rest "")
    (condition-case err
        (setq diktat--prozess
              (make-network-process
               :name "diktat"
               :family 'local            ; Unix-Socket statt TCP
               :service diktat-socket    ; bei 'local: der Pfad
               :coding 'utf-8
               :noquery t                ; beim Beenden von Emacs nicht nachfragen
               :filter #'diktat--filter
               :sentinel #'diktat--sentinel))
      (file-error
       ;; err sieht so aus: (file-error "make client process failed"
       ;; "Datei oder Verzeichnis nicht gefunden" :name …); das dritte
       ;; Element ist die eigentliche Ursache.
       (user-error "diktatd ist nicht erreichbar (%s).  Starten mit: systemctl --user start diktatd.socket"
                   (or (nth 2 err) (error-message-string err))))))
  diktat--prozess)

(defun diktat--senden (befehl)
  "BEFEHL (eine Plist wie (:cmd \"stop\")) als JSON-Zeile an diktatd senden."
  (process-send-string (diktat--verbinden)
                       (concat (json-serialize befehl) "\n")))

(defun diktat--filter (_prozess daten)
  "Eingehende DATEN in Zeilen zerlegen und jede als Ereignis verarbeiten."
  (setq diktat--rest (concat diktat--rest daten))
  (let ((zeilen (split-string diktat--rest "\n")))
    ;; Das letzte Stück ist entweder leer (Daten endeten mit \n) oder eine
    ;; angefangene Zeile; es bleibt für den nächsten Aufruf liegen.
    (setq diktat--rest (car (last zeilen)))
    (dolist (zeile (butlast zeilen))
      (unless (string-empty-p zeile)
        (condition-case err
            (diktat--ereignis (json-parse-string zeile :object-type 'alist))
          (error (message "diktat: Fehler bei Nachricht %S: %s"
                          zeile (error-message-string err))))))))

(defun diktat--sentinel (_prozess ereignis)
  "Wird aufgerufen, wenn sich der Verbindungszustand ändert (EREIGNIS)."
  (when diktat--zustand
    (message "diktat: Verbindung zu diktatd verloren (%s)" (string-trim ereignis))
    (diktat--ende)))

;;;; Ereignisse vom Dienst

(defun diktat--ereignis (nachricht)
  "Eine dekodierte NACHRICHT (Alist) von diktatd verarbeiten."
  (let ((art (alist-get 'event nachricht)))
    (pcase art
      ("bereit" nil)
      ("aufnahme"
       (diktat--setze-zustand 'aufnahme)
       ;; Hinweis z. B., wenn der Dienst auf ein anderes Mikrofon ausweicht.
       (when-let* ((hinweis (alist-get 'hinweis nachricht)))
         (message "diktat: %s" hinweis)))
      ("hinweis" (message "diktat: %s" (alist-get 'meldung nachricht)))
      ("erkenne" (diktat--setze-zustand 'erkenne))
      ("segment" (diktat--einfuegen (alist-get 'text nachricht)))
      ("fertig" (diktat--ende))
      ("abgebrochen" (diktat--ende))
      ("status"
       (message "diktatd: %s, Backend %s, Modell %s, Gerät »%s«"
                (alist-get 'zustand nachricht)
                (alist-get 'backend nachricht)
                (if (eq (alist-get 'modell_geladen nachricht) t) "geladen" "lädt noch")
                (alist-get 'geraet nachricht)))
      ("fehler"
       (message "diktatd: %s" (alist-get 'meldung nachricht))
       ;; Schlägt der Start oder die Aufnahme fehl, ist die Sitzung beim
       ;; Dienst schon beendet.  Während der Erkennung folgt dagegen noch
       ;; »fertig«, das räumt dann auf.
       (when (memq diktat--zustand '(startet aufnahme))
         (diktat--ende)))
      (_ (message "diktat: unbekanntes Ereignis %S" art)))))

(defun diktat--setze-zustand (zustand)
  "Sitzungszustand auf ZUSTAND setzen und die Mode-Line auffrischen."
  (setq diktat--zustand zustand)
  (force-mode-line-update t))

(defun diktat--ende ()
  "Sitzung lokal beenden: Zustand zurücksetzen, Marker freigeben."
  (when (markerp diktat--marker)
    ;; Ein Marker, der nirgends mehr hinzeigt, kostet beim Editieren keine Zeit.
    (set-marker diktat--marker nil))
  (setq diktat--marker nil
        diktat--modus nil)
  (diktat--setze-zustand nil))

(defun diktat--beginne (modus befehl)
  "Neue Sitzung in MODUS an Point beginnen und BEFEHL an diktatd senden."
  (barf-if-buffer-read-only)
  (diktat--verbinden)
  ;; copy-marker mit t: Einfügetyp »wandert mit«, siehe `diktat--einfuegen'.
  (setq diktat--marker (copy-marker (point) t)
        diktat--modus modus)
  (diktat--setze-zustand (if (eq modus 'datei) 'erkenne 'startet))
  (diktat--senden befehl))

(defun diktat--laeuft-meldung ()
  "Meldung, was gerade läuft (für Befehle, die jetzt nicht passen)."
  (message "diktat: %s läuft gerade (abbrechen: %s)"
           (pcase diktat--modus
             ('ptt "Push-to-Talk") ('diktat "Diktat") ('datei "Dateierkennung")
             (_ "eine Sitzung"))
           (substitute-command-keys "\\[diktat-abbrechen]")))

;;;; Text einfügen

(defun diktat--leerzeichen-noetig-p ()
  "Nicht-nil, wenn vor dem Einfügen an Point ein Leerzeichen fehlt.
Das ist der Fall, wenn das Zeichen davor weder Leerraum noch ein
Zeilenanfang ist."
  (not (or (bolp)
           (memq (char-syntax (char-before)) '(?\s ?-))
           (memq (char-before) '(?\s ?\t ?\n)))))

(defun diktat--einfuegen (text)
  "TEXT an `diktat--marker' einfügen, als eigene Undo-Gruppe."
  (dolist (f diktat-text-functions)
    (setq text (funcall f text)))
  (let ((puffer (and (markerp diktat--marker) (marker-buffer diktat--marker))))
    (cond
     ((or (null text) (string-empty-p text)) nil)
     ((not (buffer-live-p puffer))
      ;; Zielpuffer wurde geschlossen: Text nicht verlieren.
      (kill-new text)
      (message "diktat: Zielpuffer ist weg, Text liegt im Kill-Ring"))
     (t
      (with-current-buffer puffer
        (condition-case nil
            (let* ((pos (marker-position diktat--marker))
                   (punkt-dort (= (point) pos))
                   ;; Fenster, deren Cursor genau an der Einfügestelle steht,
                   ;; sollen danach hinter dem neuen Text stehen.
                   (fenster (seq-filter (lambda (w) (= (window-point w) pos))
                                        (get-buffer-window-list puffer nil t))))
              ;; Undo-Grenzen davor und danach: so entfernt ein `undo'
              ;; genau dieses Segment, samt eventuellem Leerzeichen.
              (undo-boundary)
              (save-excursion
                (goto-char diktat--marker)
                (barf-if-buffer-read-only)
                ;; Beginnt der Text selbst mit Leerraum (z. B. »neuer
                ;; Absatz«), kein zusätzliches Leerzeichen davor.
                (when (and (diktat--leerzeichen-noetig-p)
                           (not (string-match-p "\\`[[:space:]]" text)))
                  (insert " "))
                ;; Der Marker hat den Einfügetyp t und wandert daher hinter
                ;; den eingefügten Text: das nächste Segment folgt dahinter.
                (insert text))
              (undo-boundary)
              (when punkt-dort
                (goto-char diktat--marker))
              (dolist (w fenster)
                (set-window-point w diktat--marker)))
          (buffer-read-only
           (kill-new text)
           (message "diktat: Puffer ist schreibgeschützt, Text liegt im Kill-Ring"))))))))

;;;; Korrekturliste

;; Die Korrekturliste ist eine gewöhnliche Org-Tabelle:
;;
;;   | falsch  | richtig |
;;   |---------+---------|
;;   | E-Max   | Emacs   |
;;   | Org Mode| Org-mode|
;;
;; Verglichen wird ohne Rücksicht auf Groß-/Kleinschreibung und nur mit
;; ganzen Wörtern: »E-Max« passt auf »e-max«, aber nicht auf »E-Maxi«.
;; Die Datei wird nur neu gelesen, wenn sie sich geändert hat.

(defvar diktat--korrekturen nil
  "Gelesene Korrekturen als Liste von (REGEXP . RICHTIG).")

(defvar diktat--korrekturen-stand nil
  "Änderungszeit der Korrekturdatei beim letzten Lesen.")

(defun diktat--korrektur-regexp (falsch)
  "Regulären Ausdruck bauen, der FALSCH als ganzes Wort findet.
Leerzeichen in FALSCH passen auf beliebigen Leerraum."
  (concat (if (string-match-p "\\`[[:alnum:]]" falsch) "\\b" "")
          (mapconcat #'regexp-quote (split-string falsch) "[[:space:]]+")
          (if (string-match-p "[[:alnum:]]\\'" falsch) "\\b" "")))

(defun diktat--korrekturen-lesen (datei)
  "Tabelle aus DATEI lesen; Liste von (REGEXP . RICHTIG), längste zuerst."
  (let (paare)
    (with-temp-buffer
      (insert-file-contents datei)
      (goto-char (point-min))
      ;; Tabellenzeilen: beginnen mit »|«, aber keine Trennlinie »|---«.
      (while (re-search-forward "^[ \t]*|\\([^-\n].*\\)$" nil t)
        (let* ((zellen (mapcar #'string-trim
                               (split-string (match-string 1) "|")))
               (falsch (nth 0 zellen))
               (richtig (nth 1 zellen)))
          (when (and falsch richtig
                     (not (string-empty-p falsch))
                     (not (string-equal-ignore-case falsch "falsch")))
            (push (cons falsch richtig) paare)))))
    ;; Längere Einträge zuerst, damit »Org Mode« vor »Org« greift.
    (mapcar (lambda (p) (cons (diktat--korrektur-regexp (car p)) (cdr p)))
            (sort paare (lambda (a b) (> (length (car a)) (length (car b))))))))

(defun diktat--korrekturen ()
  "Aktuelle Korrekturen; liest die Datei neu, wenn sie sich geändert hat."
  (let ((datei diktat-korrekturen-datei))
    (if (not (file-readable-p datei))
        nil
      (let ((stand (file-attribute-modification-time (file-attributes datei))))
        (unless (equal stand diktat--korrekturen-stand)
          (setq diktat--korrekturen (diktat--korrekturen-lesen datei)
                diktat--korrekturen-stand stand)))
      diktat--korrekturen)))

(defun diktat-korrigieren (text)
  "Korrekturliste (`diktat-korrekturen-datei') auf TEXT anwenden."
  (let ((case-fold-search t))
    ;; Feste Syntaxtabelle: »ganzes Wort« soll nicht vom aktuellen Puffer
    ;; abhängen (in Text-Modi zählen Umlaute zu den Wortzeichen).
    (with-syntax-table text-mode-syntax-table
      (dolist (k (diktat--korrekturen))
        (setq text (replace-regexp-in-string (car k) (cdr k) text t t)))))
  text)

(defun diktat-formatieren (text)
  "Gesprochene Befehle aus `diktat-formatierung-befehle' in TEXT umsetzen.
Aus »Das war es. Neuer Absatz. jetzt weiter« wird »Das war es.\\n\\nJetzt
weiter«: Ein Komma vor dem Befehl und ein Satzzeichen dahinter fallen
weg, nach einem Zeilenumbruch beginnt der Text groß."
  (let ((case-fold-search t))
    (with-syntax-table text-mode-syntax-table
      (dolist (b diktat-formatierung-befehle)
        (setq text (replace-regexp-in-string
                    (concat "[[:blank:]]*,?[[:blank:]]*\\b"
                            (mapconcat #'regexp-quote (split-string (car b))
                                       "[[:space:]]+")
                            "\\b[.,;:!?]?[[:blank:]]*")
                    (cdr b) text t t)))))
  ;; Nach einem Umbruch groß weiterschreiben.
  (let ((case-fold-search nil))
    (replace-regexp-in-string "\n[[:lower:]]" #'upcase text t)))

;;;###autoload
(defun diktat-korrektur-hinzufuegen (falsch richtig &optional bereich)
  "Eintrag FALSCH -> RICHTIG in die Korrekturliste aufnehmen.
Mit aktiver Region ist die markierte Fehlerkennung FALSCH; sie wird
gleich auch im Puffer ersetzt (BEREICH ist dann (ANFANG . ENDE)).
Ohne Region wird nach beidem gefragt (Vorschlag: das Wort an Point)."
  (interactive
   (let* ((falsch (if (use-region-p)
                      (buffer-substring-no-properties (region-beginning) (region-end))
                    (read-string "Falsch erkannt: " (thing-at-point 'word t))))
          (richtig (read-string (format "»%s« richtig schreiben als: " falsch))))
     (list falsch richtig
           (and (use-region-p) (cons (region-beginning) (region-end))))))
  (setq falsch (string-trim falsch) richtig (string-trim richtig))
  (when (or (string-empty-p falsch) (string-empty-p richtig))
    (user-error "diktat: »falsch« und »richtig« dürfen nicht leer sein"))
  (when (or (string-search "|" falsch) (string-search "|" richtig)
            (string-search "\n" falsch) (string-search "\n" richtig))
    (user-error "diktat: »|« und Zeilenumbrüche gehen in der Tabelle nicht"))
  (when bereich
    (delete-region (car bereich) (cdr bereich))
    (goto-char (car bereich))
    (insert richtig))
  (diktat--korrektur-eintragen falsch richtig)
  (message "diktat: »%s« → »%s« in %s" falsch richtig
           (abbreviate-file-name diktat-korrekturen-datei)))

(defun diktat--korrektur-eintragen (falsch richtig)
  "Zeile FALSCH | RICHTIG an die Tabelle in `diktat-korrekturen-datei' anhängen."
  (let* ((datei diktat-korrekturen-datei)
         (offen (find-buffer-visiting datei)))
    (make-directory (file-name-directory datei) t)
    (with-current-buffer (or offen (find-file-noselect datei))
      (save-excursion
        (goto-char (point-max))
        (if (re-search-backward "^[ \t]*|" nil t)
            (end-of-line)
          ;; Neue Datei: Kopf und Tabellenkopf anlegen.
          (unless (bobp) (insert "\n"))
          (insert "#+title: Korrekturen für diktat\n\n"
                  "| falsch | richtig |\n|-\n"))
        (unless (bolp) (insert "\n"))
        (insert "| " falsch " | " richtig " |")
        (when (derived-mode-p 'org-mode)
          (org-table-align)))
      (save-buffer)
      (unless offen (kill-buffer)))))

;;;###autoload
(defun diktat-korrekturen-bearbeiten ()
  "Die Korrekturliste zum Bearbeiten öffnen."
  (interactive)
  (find-file diktat-korrekturen-datei))

;;;; Befehle

;;;###autoload
(defun diktat-ptt-toggle ()
  "Push-to-Talk: Aufnahme starten bzw. beenden.
Beim Start wird die Cursorposition gemerkt.  Nach dem zweiten Aufruf
erkennt diktatd den Text und er erscheint an dieser Stelle – auch wenn
der Cursor inzwischen woanders steht oder der Puffer gewechselt wurde.
Mit \\[undo] im Zielpuffer lässt er sich wieder entfernen."
  (interactive)
  (cond
   ((null diktat--zustand)
    (diktat--beginne 'ptt '(:cmd "start" :mode "ptt")))
   ((not (eq diktat--modus 'ptt)) (diktat--laeuft-meldung))
   ((eq diktat--zustand 'aufnahme) (diktat--senden '(:cmd "stop")))
   ((eq diktat--zustand 'startet) (message "diktat: Aufnahme startet gerade …"))
   (t (message "diktat: Erkennung läuft noch …"))))

;;;###autoload
(defun diktat-toggle ()
  "Fortlaufendes Diktat ein- bzw. ausschalten.
Der Dienst nimmt durchgehend auf und schneidet an Sprechpausen.  Jeder
Abschnitt erscheint an der Startposition, sobald er erkannt ist, während
man weiterspricht; jeder ist eine eigene Undo-Gruppe.  Beim Ausschalten
wird der letzte Abschnitt noch erkannt und eingefügt.
Aufnahme und Text sichert der Dienst unter `diktat-sicherung-ordner'."
  (interactive)
  (cond
   ((null diktat--zustand)
    (diktat--beginne 'diktat '(:cmd "start" :mode "diktat")))
   ((not (eq diktat--modus 'diktat)) (diktat--laeuft-meldung))
   ((eq diktat--zustand 'aufnahme) (diktat-stop))
   ((eq diktat--zustand 'startet) (message "diktat: Aufnahme startet gerade …"))
   (t (message "diktat: Letzter Abschnitt wird noch erkannt …"))))

;;;###autoload
(defun diktat-stop ()
  "Laufende Aufnahme beenden; was schon gesprochen ist, wird noch eingefügt."
  (interactive)
  (if (eq diktat--zustand 'aufnahme)
      (diktat--senden '(:cmd "stop"))
    (message "diktat: Keine Aufnahme aktiv")))

;;;###autoload
(defun diktat-datei-transkribieren (datei)
  "Audiodatei DATEI erkennen lassen und den Text an Point einfügen.
Fast jedes Format geht (der Dienst nutzt ffmpeg).  Lange Dateien werden
an Sprechpausen geschnitten; die Abschnitte erscheinen nacheinander.
Vorgeschlagen wird `diktat-sicherung-ordner', um eine gesicherte
Diktat-Aufnahme z. B. mit einem anderen Modell neu zu erkennen."
  (interactive
   (progn
     (when diktat--zustand
       (user-error "diktat: Es läuft schon eine Sitzung"))
     (list (read-file-name "Audiodatei: "
                           (and (file-directory-p diktat-sicherung-ordner)
                                (file-name-as-directory diktat-sicherung-ordner))
                           nil t))))
  (diktat--beginne 'datei (list :cmd "datei" :pfad (expand-file-name datei)))
  (message "diktat: Erkenne %s …" (file-name-nondirectory datei)))

;;;###autoload
(defun diktat-abbrechen ()
  "Laufende Aufnahme oder Erkennung verwerfen.
Es wird nichts mehr eingefügt.  Im Diktatmodus bleiben schon eingefügte
Abschnitte stehen (sie lassen sich mit `undo' einzeln entfernen)."
  (interactive)
  (if (not diktat--zustand)
      (message "diktat: Keine Aufnahme aktiv")
    ;; Erst lokal beenden: ein Segment, das sich mit dem Abbruch kreuzt,
    ;; findet dann keinen Marker mehr und wird nicht eingefügt.
    (diktat--ende)
    (when (process-live-p diktat--prozess)
      (diktat--senden '(:cmd "abbrechen")))
    (message "diktat: Abgebrochen")))

;;;###autoload
(defun diktat-status ()
  "Zustand von diktatd im Echobereich anzeigen."
  (interactive)
  (diktat--senden '(:cmd "status")))

(defvar-keymap diktat-befehle-map
  :doc "Tastenbelegung für diktat; an einen Präfix binden, z. B. C-c D."
  "p" #'diktat-ptt-toggle
  "d" #'diktat-toggle
  "k" #'diktat-abbrechen
  "f" #'diktat-datei-transkribieren
  "c" #'diktat-korrektur-hinzufuegen
  "e" #'diktat-korrekturen-bearbeiten
  "s" #'diktat-status)

;;;; Mode-Line

(defun diktat--anzeige ()
  "Text für die Mode-Line je nach Zustand."
  (pcase diktat--zustand
    ((or 'startet 'aufnahme)
     (if (eq diktat--modus 'diktat)
         (propertize " ●Diktat " 'face 'error)
       (propertize " ●Aufnahme " 'face 'error)))
    ('erkenne (propertize " …erkenne " 'face 'warning))
    (_ "")))

;;;###autoload
(define-minor-mode diktat-mode
  "Globaler Modus für diktat: zeigt den Zustand in der Mode-Line.
Die Anzeige steht in `mode-line-misc-info' und ist daher auch sichtbar,
wenn Minor-Modes ausgeblendet werden (etwa mit minions)."
  :global t
  :group 'diktat
  (let ((eintrag '(diktat-mode (:eval (diktat--anzeige)))))
    (if diktat-mode
        (add-to-list 'mode-line-misc-info eintrag)
      (setq mode-line-misc-info (delete eintrag mode-line-misc-info))))
  (force-mode-line-update t))

(provide 'diktat)
;;; diktat.el ends here
