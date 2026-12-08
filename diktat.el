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
;;   Emacs -> Dienst:  {"cmd": "start", "mode": "ptt"}   {"cmd": "stop"}
;;                     {"cmd": "abbrechen"}              {"cmd": "status"}
;;   Dienst -> Emacs:  {"event": "aufnahme", "geraet": "…"}  {"event": "erkenne"}
;;                     {"event": "segment", "nr": 1, "text": "…"}
;;                     {"event": "fertig"}    {"event": "abgebrochen"}
;;                     {"event": "fehler", "meldung": "…"}
;;
;; Befehle:
;;
;;   `diktat-ptt-toggle'  Erster Aufruf startet die Aufnahme, zweiter stoppt
;;                        sie.  Der Text erscheint dort, wo der Cursor beim
;;                        Start stand – auch wenn man inzwischen woanders ist.
;;   `diktat-abbrechen'   Aufnahme verwerfen, nichts einfügen.
;;   `diktat-status'      Zustand des Dienstes anzeigen.
;;
;; Einrichtung (siehe README.org):
;;
;;   (add-to-list 'load-path "~/git/diktat")
;;   (require 'diktat)
;;   (diktat-mode 1)                                 ; Anzeige in der Mode-Line
;;   (keymap-global-set "C-c D" diktat-befehle-map)  ; C-c D p, C-c D k, …

;;; Code:

(require 'json)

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

(defcustom diktat-text-functions nil
  "Funktionen, die erkannten Text vor dem Einfügen bearbeiten.
Jede Funktion bekommt einen String und gibt einen String zurück.  Sie
werden der Reihe nach angewendet; das Ergebnis der einen ist die
Eingabe der nächsten.  Beispiel:

  (add-hook \\='diktat-text-functions #\\='string-trim)"
  :type 'hook)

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
  (setq diktat--marker nil)
  (diktat--setze-zustand nil))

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
                (when (diktat--leerzeichen-noetig-p)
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

;;;; Befehle

;;;###autoload
(defun diktat-ptt-toggle ()
  "Push-to-Talk: Aufnahme starten bzw. beenden.
Beim Start wird die Cursorposition gemerkt.  Nach dem zweiten Aufruf
erkennt diktatd den Text und er erscheint an dieser Stelle – auch wenn
der Cursor inzwischen woanders steht oder der Puffer gewechselt wurde.
Mit \\[undo] im Zielpuffer lässt er sich wieder entfernen."
  (interactive)
  (pcase diktat--zustand
    ('nil
     (barf-if-buffer-read-only)
     (diktat--verbinden)
     ;; copy-marker mit t: Einfügetyp »wandert mit«, siehe `diktat--einfuegen'.
     (setq diktat--marker (copy-marker (point) t))
     (diktat--setze-zustand 'startet)
     (diktat--senden '(:cmd "start" :mode "ptt")))
    ('aufnahme
     (diktat--senden '(:cmd "stop")))
    ('startet (message "diktat: Aufnahme startet gerade …"))
    ('erkenne (message "diktat: Erkennung läuft noch …"))))

;;;###autoload
(defun diktat-abbrechen ()
  "Laufende Aufnahme oder Erkennung verwerfen; es wird nichts eingefügt."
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
  "k" #'diktat-abbrechen
  "s" #'diktat-status)

;;;; Mode-Line

(defun diktat--anzeige ()
  "Text für die Mode-Line je nach Zustand."
  (pcase diktat--zustand
    ((or 'startet 'aufnahme) (propertize " ●Aufnahme " 'face 'error))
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
