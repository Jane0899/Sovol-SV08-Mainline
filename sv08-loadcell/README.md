# sv08-loadcell – Wägezellen-Homing und Auto-Z-Offset für den Sovol SV08 (Mainline-Klipper)

Erweiterung zu dieser Anleitung für SV08 mit **Original-Hardware**: induktive Probe und Sovols Wägezelle hinten rechts („probe_pressure“, PE12). Umgebaute Drucker (Eddy, andere Probe …) werden nicht unterstützt.

## Was es macht

- **Z-Homing auf der Wägezelle (`LOADCELL_HOME`)**: Die induktive Probe fährt mit 30 mm/s schnell über die Wägezelle, danach setzt die Düse mit 0,1 mm/s auf. Wiederholgenauigkeit ca. **0,006 mm**.
- **Automatischer Z-Offset vor jedem Druck (`AUTO_Z_OFFSET`)**: Die Düse auf der Wägezelle ist die Z-Referenz. Die induktive Probe misst über der Zelle und am Bett direkt davor. Daraus ergibt sich der Offset. Gemessen wird bei Drucktemperatur, weil sich die Düse ausdehnt.
- **Kalibrierungs-Assistent (`CALIBRATE_SV08`)**: Dialoge in Mainsail führen durch Sensor-Check, automatische Messreihen, Z-Nullpunkt, Papiertest (bei einer Nachkalibrierung überspringbar) und Input Shaper. Die Ergebnisse landen per `SAVE_CONFIG` in der `printer.cfg`.
- **Erprobte Config** vom Referenzgerät, dazu Makros: Motoren bleiben nach dem Druck an und gehen nach 10 min Leerlauf aus. Homing und QGL laufen nur, wenn nötig. Außerdem `M600`, Abluftlüfter (`M106 P3`) und getrennte Bauteillüfter.
- **Updates über Mainsail** (Update-Tab, Moonraker Update-Manager). Braucht ein Update mehr als neue Dateien, fordert Klipper beim Start dazu auf, im Terminal `UPGRADE_CONFIG` einzugeben (siehe [Updates](#updates)). Der Updater folgt `main`, dort liegt nur der freigegebene Stand. Entwickelt wird im Branch `dev`.

### Warum nicht Sovols `Z_OFFSET_CALIBRATION`?

Die Sovol-Wägezelle reagiert träge: im Mittel etwa **0,15 s** nach dem Kontakt, und sie misst nur etwa alle **80 ms**. Die Streuung wächst deshalb ziemlich genau mit der Anfahrgeschwindigkeit (Messreihe am Referenzgerät, je 10 Messungen):

| Anfahrt | Streuung (range) | Standardabweichung |
|---|---|---|
| 0,1 mm/s | 0,007 mm | 0,002 mm |
| 0,25 mm/s | 0,022 mm | 0,007 mm |
| 1 mm/s (Sovol) | 0,079 mm | 0,026 mm |
| 3 mm/s | 0,251 mm | 0,081 mm |

Wer die ganze Strecke mit 0,1 mm/s fährt, wartet ewig. Schnelles Anfahren drückt die Düse dagegen weit in die Zelle, bevor sie meldet: Bei 10 mm/s sind das rund 1,5 mm. Deshalb übernimmt die induktive Probe die Grobannäherung, und nur das letzte Stück fährt die Düse langsam.

### Warum X/Y vorne homen?

Diese Config homt X und Y auf 0, also vorne bzw. links. Hinten liegen die Anschläge ungünstig, sehr nahe an den Riemen, und beim sensorlosen Homing verliert man dort Schritte. Dass Sovol hinten homt, ist kein Argument dafür.

## Voraussetzungen

- Die Anleitung im Hauptordner ([deutsch](../README.de.md) / [englisch](../README.md)) **bis einschließlich Schritt 7**: Mainline-Klipper, Moonraker, Mainsail und Crowsnest per KIAUH, beide MCUs mit Klipper-Firmware. Dieser Installer ist dort Schritt 8.

## Installation

Per SSH auf dem Drucker, als normaler Benutzer (nicht root):

```bash
curl -fsSL https://raw.githubusercontent.com/Jane0899/Sovol-SV08-Mainline/main/sv08-loadcell/get.sh | bash
```

Das klont das Repo nach `~/Sovol-SV08-Mainline` und startet den Installer. Liegt dort schon ein Klon von Rappetors Repo, wird er nach `~/Sovol-SV08-Mainline.old-<Datum>` verschoben. Von Hand geht es genauso:

```bash
git clone https://github.com/Jane0899/Sovol-SV08-Mainline.git ~/Sovol-SV08-Mainline
~/Sovol-SV08-Mainline/sv08-loadcell/install.sh
```

Der Installer:
1. prüft Klipper, Moonraker, Mainsail und die beiden MCUs,
2. **sichert** alle alten Configs und Sovol-Reste nach `~/printer_data/backup/sv08-loadcell-<Datum>/` und räumt sie dann weg (zusätzlich gibt es ein Archiv des kompletten Config-Ordners),
3. spielt das Modul, die Configs, Numpy (für den Input Shaper) und Moonraker-timelapse ein. Die MCU-Seriennummern liest er aus der alten `printer.cfg` oder fragt nach,
   **härtet Sovols USB-Automount** vom Werks-Image: Das führte beim bloßen Einstecken eines Sticks als root `test.sh` aus, verband sich mit dem WLAN aus `wifi.cfg` und installierte `.deb`-Pakete samt Neustart. Übrig bleibt: Stick mounten (ohne Ausführrechte). Der Installer fragt, was mit den `.gcode`-Dateien passiert: als `USB-…` auf den Drucker **verschieben** (Stick wird geleert), **kopieren** (Stick bleibt unverändert) oder **nur einbinden** (unter `USB/` sichtbar, solange der Stick steckt). Ändern lässt sich das später in `/etc/default/sv08-usbmount` (`USB_MODE=move|copy|mount`),
4. trägt den Updater (und `[timelapse]`) in `moonraker.conf` ein,
5. startet Klipper und Moonraker neu.

Danach in Mainsail in der Konsole **`CALIBRATE_SV08`** eingeben und den Dialogen folgen. Das dauert ca. 60 Minuten. Bett leer räumen und ein Blatt Papier bereitlegen. Das Bett heizt dabei auf 60 °C: Es wärmt die induktive Probe durch, und der Abstand Probe/Düsenkontakt für die Filament-Erkennung soll im Zustand eines echten Druckstarts gemessen werden. Für andere Temperaturen: `CALIBRATE_SV08 TEMP=240 BED=80`.

### Slicer

Start-G-Code (OrcaSlicer):
```
START_PRINT EXTRUDER_TEMP=[nozzle_temperature_initial_layer] BED_TEMP=[bed_temperature_initial_layer_single]
```
End-G-Code: `END_PRINT`. Braucht ein Filament einen eigenen Z-Abstand, im Filament-Start-G-Code `FILAMENT_Z_ADJUST Z=0.015` (Wert in mm). Zurückgesetzt wird automatisch in `END_PRINT`/`CANCEL_PRINT`, ein Filament-End-G-Code ist nicht nötig. Nicht `SET_GCODE_OFFSET Z_ADJUST`, das würde `AUTO_Z_OFFSET_SAVE_CORRECTION` als Babystep mitzählen. Für Timelapse unter „Before layer change“: `TIMELAPSE_TAKE_FRAME`.

## Dateien

| Datei | Was | Updates |
|---|---|---|
| `printer.cfg` | **deine** Datei: gerätespezifische Werte, eigene Anpassungen am Ende, darunter der `SAVE_CONFIG`-Block | wird nie überschrieben |
| `sv08-macros.cfg`, `sv08-loadcell.cfg`, `sv08-menu.cfg` | Symlinks ins Repo | kommen mit jedem Update – dort nichts ändern, Overrides in `printer.cfg` |
| `klipper/klippy/extras/sv08_loadcell.py`, `service_restart.py`, `sv08_tap.py`, `sv08_upgrade.py` | Symlinks auf die Module, Abschnitte in `sv08-loadcell.cfg`. Kommt mit einem Update ein neues Modul dazu, legt `sv08_loadcell.py` dessen Symlink beim Start selbst an | kommen mit jedem Update |

Eigene Makros oder Änderungen kommen ans Ende der `printer.cfg`. Eine gleichnamige Sektion oder Option dort überschreibt die aus den `sv08-*.cfg`.

## Befehle

| Befehl | Zweck |
|---|---|
| `CALIBRATE_SV08 [TEMP=220] [BED=60]` | Kalibrierungs-Assistent (einzelne Schritte: `STEP=SENSOR`, `HOME`, `PROBE_TUNE`, `LOADCELL_TUNE`, `HEAT`, `ZOFFSET`, `PAPER`, `SHAPER`, `FINISH`) |
| `AUTO_Z_OFFSET` | Z-Offset messen und setzen (läuft in `START_PRINT` automatisch) |
| `BED_SOAK_WAIT [RATE=0.004] [MAX_WAIT=7200]` | Warten, bis sich das Bett nach dem Aufheizen gesetzt hat (läuft in `START_PRINT` automatisch, `START_PRINT SOAK=0` überspringt es) |
| `FILAMENT_Z_ADJUST Z=0.015` | Z-Anpassung fürs Filament (absolut, `Z=0` hebt sie auf). Gehört in den Filament-Start-G-Code des Slicers statt `SET_GCODE_OFFSET Z_ADJUST=…`. `END_PRINT`/`CANCEL_PRINT` setzen sie zurück. Zählt nicht als Babystep |
| `AUTO_Z_OFFSET_SAVE_CORRECTION` | Babystep seit dem letzten `AUTO_Z_OFFSET` als Korrektur übernehmen, z.B. nach einer Feinkorrektur im Druck. Danach `SAVE_CONFIG` |
| `MAINTENANCE_CALIBRATE_Z [TEMP=220]` | Z-Nullpunkt neu messen und speichern (ohne Papiertest) |
| `LOADCELL_HOME` | Z homen (macht `G28` automatisch) |
| `LOADCELL_WAIT_RELEASE [TIMEOUT=5]` | warten, bis die Wägezelle wieder frei ist (statt starrem `G4`) |
| `LOADCELL_ACCURACY`, `LOADCELL_RELEASE_TIME`, `PROBE_OVERTRAVEL`, `RETRACT_TIME` | Messwerkzeuge |
| `SERVICE_RESTART` | Klipper-Dienst über Moonraker/systemd neu starten. Nötig, wenn ein Modul von Hand geändert wurde: `RESTART` und `FIRMWARE_RESTART` lesen nur die Config neu, geänderter Python-Code bleibt alt (ein Update im Update-Tab startet den Dienst selbst neu). Nicht während eines Drucks |
| `UPGRADE_CONFIG` | Config nach einem Update anpassen, wenn Klipper beim Start dazu auffordert. Führt `install.sh --upgrade` aus und startet danach neu. Nicht während eines Drucks |
| `TAP_TEST X= Y=` | experimentell: Düsenkontakt mit dem Beschleunigungssensor gegen die induktive Probe prüfen (nur relativ zwischen Stellen auswerten) |

## Updates

1. Im Mainsail-Update-Tab `sv08-loadcell` aktualisieren. Moonraker holt den neuen Stand und startet Klipper neu, das reicht für Makros und Module.
2. Zeigt Mainsail danach im Benachrichtigungs-Glöckchen oben (und rot im Terminal) **„sv08-loadcell: config upgrade needed … enter UPGRADE_CONFIG in the console“**, im Terminal `UPGRADE_CONFIG` eingeben. Das passt `printer.cfg`/`moonraker.conf`/Systemdateien an (wie ein erneuter Installer-Lauf, ohne Rückfragen, `printer.cfg` bleibt sonst unverändert), zeigt den Ablauf im Terminal und startet Klipper (und falls nötig Moonraker) neu. Protokoll: `logs/sv08-upgrade.log`.
3. Der Installer richtet `sudo` ohne Passwort ein (`/etc/sudoers.d/90-sv08-<benutzer>-nopasswd`), weil `UPGRADE_CONFIG` ohne Terminal läuft und niemand ein Passwort eingeben kann. Wer vor dieser Änderung installiert hat und dessen `sudo` ein Passwort will: `UPGRADE_CONFIG` meldet das, dann einmal per SSH `~/Sovol-SV08-Mainline/sv08-loadcell/install.sh --upgrade` aufrufen (fragt einmal nach dem Passwort). Danach geht alles über das Terminal.

## Wichtig

- **Die induktive Probe nie mit 70 mm/s oder mehr fahren.** Die Z-Motoren verlieren beim abrupten Stopp Schritte, am Referenzgerät waren es 1,67 mm, ohne Fehlermeldung. Der Assistent testet höchstens 50 mm/s und prüft nach jeder Geschwindigkeit, ob Z gewandert ist.
- **Homing:** Ein normales `G28` fährt Z nur grob über die induktive Probe an (schnell, Filament an der Düse stört nicht). Genau mit der Düse auf der Wägezelle wird nur gemessen, wo es zählt: in `AUTO_Z_OFFSET` beim Druckstart und in den Messreihen des Assistenten.
- **Filament an der Düse** verfälscht die Messung auf der Wägezelle. Der Assistent misst den Abstand Probe/Düsenkontakt bei sauberer Düse heiß, warm und kalt (nur beim Abkühlen) und speichert Bezugswert, Temperaturkoeffizient und Toleranz (`contact_gap`, `contact_gap_coeff`, `blob_tolerance`). Liegt eine Messung in `AUTO_Z_OFFSET` darunter, reinigt es die Düse und misst genau neu, bis zu dreimal. Ist sie danach immer noch nicht sauber, bricht der Druck ab: Mit falschem Nullpunkt hält die erste Lage nicht. Direkt nach einer Reinigung (wie in `START_PRINT`) gilt erst ein Abstand von mehr als 0,1 mm unter dem erwarteten als Filament, kleinere Abweichungen sind Drift. `START_PRINT` reinigt ohnehin direkt vor `AUTO_Z_OFFSET` bei Drucktemperatur. Mit `auto_clean: False` unter `[sv08_loadcell]` wird nicht gereinigt, der Druck bricht dann bei Filament an der Düse sofort ab.
- `AUTO_Z_OFFSET` bricht den Druck ab, wenn der gemessene Offset mehr als 1 mm von der Kalibrierung abweicht (`max_offset`).
- **Das Bett setzt sich nach dem Aufheizen noch minutenlang.** Am Referenzgerät hob es sich bei 65 °C relativ zur Wägezelle erst um 0,1 mm und sank dann über 30 Minuten um 0,16 mm. `AUTO_Z_OFFSET` misst richtig, aber nur für den Moment: Ein kalt gestarteter Druck wurde ohne Warten zu hoch. `START_PRINT` wartet deshalb mit `BED_SOAK_WAIT`, bis sich die Höhe um weniger als `soak_rate` (0,004 mm/min) ändert. Gemessen wird alle `soak_interval` (15 s) mit der Probe, ohne Düsenkontakt; die Änderung ergibt sich aus den Werten der letzten `soak_window` (90 s), und zwei Prüfungen in Folge müssen bestehen. Bei warmem Drucker kostet das etwa zwei Minuten. Ist das Bett nach `soak_max_wait` (2 Stunden) nicht stabil, bricht der Druckstart ab, statt mit unsicherer Höhe zu drucken. `START_PRINT SOAK=0` überspringt das Warten.

### Filament leer

- **Runout im Druck:** Klipper pausiert, und `_FILAMENT_RUNOUT` meldet „Filament leer“ in der Konsole, als Mainsail-Dialog und auf dem Display.
- **Filament in der Pause eingelegt:** Meldung „Filament erkannt“ (`_FILAMENT_INSERT`).
- **`RESUME` ohne Filament:** Die offizielle `mainsail.cfg` verweigert das Fortsetzen selbst, eingestellt über `_CLIENT_VARIABLE` in `sv08-macros.cfg`. Dort stehen auch Parkposition (X344 Y364), 10 mm Z-Hub und 1 mm Rückzug für Mainsails `PAUSE`/`RESUME`.
- **Druckstart ohne Filament:** Der Sensor meldet nur Wechsel, merkt das also nicht. `START_PRINT` warnt deshalb gleich am Anfang und pausiert nach der Vorbereitung, vor der ersten Lage (`_FILAMENT_START_CHECK`).

Voraussetzungen: die offizielle `mainsail.cfg` (Symlink von KIAUH), und in `[filament_switch_sensor filament_sensor]` die Zeilen `runout_gcode: _FILAMENT_RUNOUT` und `insert_gcode: _FILAMENT_INSERT` (Vorlage und Installer tragen sie ein).

### Nach einem Klipper-Update

Nach einem Update von Klipper oder der MCU-Firmware `CALIBRATE_SV08` einmal laufen lassen (Papiertest überspringen). Am Referenzgerät hat sich beim Update von v0.13.0-572 auf -826 die Auslösehöhe der induktiven Probe um etwa 0,08 mm verschoben. Für den Z-Offset spielt das keine Rolle (Bett und Zelle werden gleich gemessen), aber das Abstandsmodell für die Filament-Erkennung muss neu gemessen werden.

## Zurück zum alten Stand

Alles, was der Installer weggeräumt hat, liegt in `~/printer_data/backup/sv08-loadcell-<Datum>/` (Pfade relativ zum Home-Verzeichnis). Dazu gibt es `config-komplett.tar.gz`.
