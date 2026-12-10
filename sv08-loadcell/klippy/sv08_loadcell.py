# Sovol SV08: Z-Homing auf der Wägezelle + automatischer Z-Offset
#
# Die Wägezelle hinten rechts (Sovol "probe_pressure", PE12) ist der
# stepper_z-Endstop. Sie reagiert träge (~0,15 s Verzögerung, ~80 ms
# Messtakt), deshalb:
#   LOADCELL_HOME  - induktive Probe grob und schnell über der Zelle, dann
#                    Düse ganz langsam (0,1 mm/s) auf die Zelle
#   AUTO_Z_OFFSET  - Düse auf Zelle (= Z-Referenz), induktive Probe über der
#                    Zelle und am Bett -> SET_GCODE_OFFSET Z
#   CALIBRATE_SV08 - Assistent (Mainsail-Dialoge): Sensor-Check, Messreihen
#                    für Probe und Wägezelle, Z-Nullpunkt, Papiertest,
#                    Input Shaper - Ergebnisse per SAVE_CONFIG
#
# Copyright (C) 2026  Jane0899
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging, math, os
from . import probe as probe_mod

def link_sibling_modules():
    # Die anderen Module im Repo-Ordner dieser Datei (service_restart,
    # sv08_tap, sv08_upgrade, ...) nach klippy/extras verlinken. Der Updater
    # in Mainsail macht nur git pull und startet Klipper neu, er legt keine
    # Symlinks an. Ohne das würde ein Update mit einem neuen Modul Klipper
    # lahmlegen ("not a valid config section"). Gibt die Modulnamen zurück
    extras = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(os.path.realpath(__file__))
    names = sorted(f[:-3] for f in os.listdir(repo)
                   if f.endswith('.py') and f != 'sv08_loadcell.py')
    for name in names:
        link = os.path.join(extras, name + '.py')
        target = os.path.join(repo, name + '.py')
        if os.path.realpath(link) == target:
            continue
        try:
            tmp = link + '.sv08tmp'
            if os.path.lexists(tmp):
                os.remove(tmp)
            os.symlink(target, tmp)
            os.replace(tmp, link)
            logging.info("sv08_loadcell: Modul %s verlinkt", name)
        except OSError:
            logging.exception("sv08_loadcell: %s nicht verlinkbar", name)
            continue
        # Klipper-Repo sauber halten (Moonraker meldet es sonst als "dirty"
        # und sperrt dessen Updates)
        excl = os.path.join(extras, '..', '..', '.git', 'info', 'exclude')
        entry = 'klippy/extras/%s.py' % (name,)
        try:
            with open(excl) as f:
                known = entry in f.read().split('\n')
            if not known:
                with open(excl, 'a') as f:
                    f.write(entry + '\n')
        except OSError:
            pass
    return names

def move_time(dist, speed, accel):
    # Dauer einer Fahrt aus dem Stand in den Stand (Trapez/Dreieck)
    if dist >= speed * speed / accel:
        return 2. * speed / accel + (dist - speed * speed / accel) / speed
    return 2. * math.sqrt(dist / accel)

def move_dist_at(t, dist, speed, accel):
    # Zurückgelegte Strecke nach Zeit t innerhalb dieser Fahrt
    total = move_time(dist, speed, accel)
    if t <= 0.:
        return 0.
    if t >= total:
        return dist
    v_peak = min(speed, math.sqrt(dist * accel))
    t_acc = v_peak / accel
    if t <= t_acc:
        return .5 * accel * t * t
    d_acc = .5 * accel * t_acc * t_acc
    t_cruise = total - 2. * t_acc
    if t <= t_acc + t_cruise:
        return d_acc + v_peak * (t - t_acc)
    td = total - t
    return dist - .5 * accel * td * td

def trigger_speed(dist, speed, accel):
    # Geschwindigkeit nach 'dist' mm Anfahrt aus dem Stand (Ziel weit
    # unterhalb, also noch keine Bremsphase) - bei zu kurzer Anfahrt wird die
    # Sollgeschwindigkeit nicht erreicht
    return min(speed, math.sqrt(2. * accel * max(dist, 0.)))

def stats(values):
    n = len(values)
    avg = sum(values) / n
    srt = sorted(values)
    med = srt[n // 2] if n % 2 else (srt[n // 2 - 1] + srt[n // 2]) / 2.
    sd = math.sqrt(sum((v - avg) ** 2 for v in values) / n)
    return min(values), max(values), max(values) - min(values), avg, med, sd

class SV08Loadcell:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.name = config.get_name()
        # Z zuletzt genau auf der Wägezelle gehomt (nicht grob, seitdem keine
        # Verschiebung gemessen). TAP_TEST homt dann nicht noch einmal
        self.z_precise = False
        # Düsenposition über der Wägezelle
        self.loadcell_xy = config.getfloatlist('loadcell_xy_position',
                                               (289., 361.), count=2)
        # Probe-Position am Bett für AUTO_Z_OFFSET (Standard: zero_reference
        # des Meshs) - nahe an der Zelle, damit Gantry-Schräge und
        # Bettwölbung nicht in den Offset eingehen
        self.bed_xy = config.getfloatlist('bed_xy_position', None, count=2)
        self.safe_z = config.getfloat('safe_z', 5., above=0.)
        self.travel_speed = config.getfloat('travel_speed', 100., above=0.)
        self.lift_speed = config.getfloat('lift_speed', 15., above=0.)
        # LOADCELL_HOME
        self.coarse_speed = config.getfloat('coarse_speed', 30., above=0.)
        self.home_speed = config.getfloat('home_speed', .1, above=0.)
        self.home_clearance = config.getfloat('home_clearance', .2, minval=0.)
        self.probe_contact_gap = config.getfloat('probe_contact_gap', .05)
        self.max_slow_travel = config.getfloat('max_slow_travel', 1.5,
                                               above=0.)
        self.xy_lift = config.getfloat('xy_lift', 5., above=0.)
        self.release_timeout = config.getfloat('release_timeout', 2., above=0.)
        # Filament an der Düse verfälscht das Homing: seit dem Start noch nie
        # gereinigt oder Abstand Probe/Kontakt zu klein -> CLEAN_NOZZLE
        self.auto_clean = config.getboolean('auto_clean', True)
        # Was LOADCELL_HOME bei Filament an der Düse tut (ON_BLOB): rough =
        # grob über die Probe homen (normales G28), clean = reinigen und neu
        # homen (AUTO_Z_OFFSET), error = abbrechen (Messreihen)
        self.blob_mode = 'rough'
        # Normales Homing (G28) fährt nur grob über die induktive Probe an.
        # Die Düse auf der Wägezelle (genau) nur, wo es zählt: AUTO_Z_OFFSET,
        # Messreihen des Assistenten (dort ROUGH=0)
        self.home_precise = False
        # Abstand Probe/Düsenkontakt bei sauberer Düse, vom Assistenten
        # gemessen: contact_gap bei contact_gap_temp, Änderung pro Kelvin
        # contact_gap_coeff (die Düse dehnt sich). Liegt ein Homing mehr
        # als blob_tolerance darunter, hängt etwas an der Düse
        self.contact_gap = config.getfloat('contact_gap', None)
        self.contact_gap_temp = config.getfloat('contact_gap_temp', 220.)
        self.contact_gap_coeff = config.getfloat('contact_gap_coeff', None)
        self.blob_tolerance = config.getfloat('blob_tolerance', .06,
                                              above=0.)
        self.cleaning = False
        # AUTO_Z_OFFSET
        self.z_correction = config.getfloat('z_correction', 0.)
        self.max_offset = config.getfloat('max_offset', 1., above=0.)
        self.last_offset = None
        # BED_SOAK_WAIT: Beim Aufheizen ändert sich die Betthöhe relativ zur
        # Wägezelle (gemessen bei 65 °C: erst +0,1 mm, dann über 30 min
        # -0,16 mm; TAP_TEST bestätigt, dass das Bett wandert, nicht die
        # Probe). AUTO_Z_OFFSET stimmt nur für den Moment der Messung, ein
        # kalt gestarteter Druck wird sonst zu hoch. Warten, bis sich die
        # Höhe um weniger als soak_rate (mm/min) ändert. Gemessen wird alle
        # soak_interval Sekunden, die Änderung als Gerade durch die Werte
        # der letzten soak_window Sekunden: eine Einzelmessung streut um
        # ~0,004 mm, über 15 s wäre die Grenze im Rauschen. Nach
        # soak_max_wait Sekunden bricht der Druckstart ab (0 = nicht warten):
        # wie lange z.B. 100 °C für ABS/ASA brauchen, ist nicht gemessen
        self.soak_rate = config.getfloat('soak_rate', .004, above=0.)
        self.soak_interval = config.getfloat('soak_interval', 15., minval=0.)
        self.soak_window = config.getfloat('soak_window', 90., minval=30.)
        self.soak_max_wait = config.getfloat('soak_max_wait', 7200.,
                                             minval=0.)
        # Z-Anpassung aus dem Filamentprofil (FILAMENT_Z_ADJUST), zählt beim
        # Übernehmen des Babysteps nicht mit
        self.filament_adjust = 0.
        self.last_result = {}
        self.wizard = {'temp': 220, 'bed': self.WIZARD_BED_TEMP}
        self.z_endstop = None
        self.toolhead = None
        self.printer.register_event_handler("klippy:connect",
                                            self._handle_connect)
        for cmd, desc in [
                ('LOADCELL_HOME',
                 "Z homen: induktive Probe grob, dann Düse langsam auf die"
                 " Wägezelle"),
                ('AUTO_Z_OFFSET',
                 "Z-Offset messen (Düse auf Wägezelle, Probe über Zelle und"
                 " Bett) und setzen"),
                ('AUTO_Z_OFFSET_SAVE_CORRECTION',
                 "Babystep seit dem letzten AUTO_Z_OFFSET als Korrektur"
                 " übernehmen (danach SAVE_CONFIG)"),
                ('FILAMENT_Z_ADJUST',
                 "Z-Anpassung fürs Filament setzen (Z=mm, absolut; Z=0 hebt"
                 " sie auf). Zählt nicht als Babystep"),
                ('BED_SOAK_WAIT',
                 "Warten, bis sich die Betthöhe relativ zur Wägezelle nicht"
                 " mehr ändert (Probe, ohne Düsenkontakt)"),
                ('LOADCELL_WAIT_RELEASE',
                 "Warten, bis die Wägezelle wieder frei meldet (statt G4)"),
                ('LOADCELL_ACCURACY',
                 "Wiederholgenauigkeit der Wägezelle messen"),
                ('LOADCELL_RELEASE_TIME',
                 "Abklingzeit der Wägezelle nach dem Antippen messen"),
                ('PROBE_OVERTRAVEL',
                 "Nachlauf der induktiven Probe nach dem Auslösen messen"),
                ('RETRACT_TIME', "Dauer einer Z-Fahrt berechnen"),
                ('_CLEAN_MOVE',
                 "Move in machine coordinates (no bed mesh, no gcode"
                 " offset): X= Y= Z= F=mm/min"),
                ('CALIBRATE_SV08',
                 "Kalibrierungs-Assistent (Mainsail-Dialoge)")]:
            self.gcode.register_command(cmd, getattr(self, 'cmd_' + cmd),
                                        desc=desc)
        # Die anderen Module ([service_restart], [sv08_tap], [sv08_upgrade]
        # in sv08-loadcell.cfg): nach einem Update fehlende Symlinks anlegen
        # und laden. Steht ihr Abschnitt vor diesem, hat Klipper sie mangels
        # Datei übersprungen - load_object holt das nach
        for name in link_sibling_modules():
            if config.has_section(name):
                self.printer.load_object(config, name)
    def _handle_connect(self):
        self.toolhead = self.printer.lookup_object('toolhead')
        qe = self.printer.lookup_object('query_endstops')
        for endstop, name in qe.endstops:
            if name in ('stepper_z', 'z'):
                self.z_endstop = endstop
        if self.z_endstop is None:
            raise self.printer.config_error(
                "%s: kein Z-Endstop gefunden ([stepper_z] endstop_pin muss die"
                " Wägezelle sein)" % (self.name,))
        if self.bed_xy is None:
            mesh = self.printer.lookup_object('bed_mesh', None)
            zref = None
            if mesh is not None and hasattr(mesh.bmc, 'probe_mgr'):
                zref = mesh.bmc.probe_mgr.get_zero_ref_pos()
            if zref is None:
                raise self.printer.config_error(
                    "%s: bed_xy_position setzen oder [bed_mesh]"
                    " zero_reference_position konfigurieren" % (self.name,))
            self.bed_xy = list(zref)
    def get_status(self, eventtime):
        return {'z_correction': self.z_correction,
                'last_offset': self.last_offset,
                'filament_adjust': self.filament_adjust,
                'last_result': self.last_result}
    # Hilfsfunktionen
    def _settings(self):
        return self.printer.lookup_object('configfile').get_status(
            None)['settings']
    def _z_accel(self):
        return self._settings()['printer'].get('max_z_accel', 100.)
    def _z_min(self):
        kin = self.toolhead.get_kinematics()
        return kin.get_status(self.reactor.monotonic())['axis_minimum'][2]
    def _homed(self):
        return self.toolhead.get_status(
            self.reactor.monotonic())['homed_axes']
    def _check_homed(self, gcmd):
        homed = self._homed()
        if 'x' not in homed or 'y' not in homed or 'z' not in homed:
            raise gcmd.error("Erst homen (G28)")
    def _probe(self):
        probe = self.printer.lookup_object('probe')
        endstop = probe.mcu_probe
        if not hasattr(endstop, 'get_steppers'):
            # Neuere Klipper-Versionen verschachteln den MCU-Endstop
            endstop = endstop.mcu_endstop
        return probe, endstop
    def _query(self):
        mcu = self.z_endstop.get_mcu()
        pt = mcu.estimated_print_time(self.reactor.monotonic())
        return pt, self.z_endstop.query_endstop(pt)
    # Die Wägezelle meldet einen Kontakt erst ~0,2 s später. "Frei" zählt
    # deshalb erst, wenn es so lange durchgehend frei bleibt
    LOADCELL_SETTLE = .3
    # Abfrageabstand des Wägezellen-Pins vom Host aus (jede Abfrage ist ein
    # USB-Befehl). Die Zelle ändert sich nur etwa alle 80 ms
    LOADCELL_POLL = .01
    # Assistent: Abstand Probe/Kontakt bei so vielen Temperaturen messen,
    # Mindestspanne für den Temperaturkoeffizienten
    GAP_SAMPLES = 3
    GAP_MIN_SPAN = 30.
    # Messpunkte Abstand Probe/Kontakt: warm (gehalten), kalt (abkühlen bis unter)
    GAP_COLD_TEMP = 50.
    GAP_WARM_TEMP = 130.
    # Filament-Grenze, wo das Modell unsicher ist (Messreihe, TAP_TEST kalt).
    # Ein echter Blob kostet deutlich mehr (gemessen: 0,36 mm)
    TAP_BLOB_TOL = .15
    # Direkt nach einer Reinigung gilt erst so viel unter dem erwarteten
    # Abstand als Filament (sonst Drift): grob homen setzte Z sonst um die
    # Differenz zu tief (beobachtet: 0,03-0,07 mm, schlechte Haftung)
    FRESH_CLEAN_AGE = 120.
    # Druckstart: so oft reinigen und neu messen, dann abbrechen
    MAX_BLOB_CLEANS = 3
    FRESH_BLOB_TOL = .15
    # Untergrenze für blob_tolerance aus der Kalibrierung. Nach einer
    # Reinigung bleibt ein Film von ~0,03 mm, dazu die Wärmedrift der Probe
    # (s. WIZARD_BED_TEMP). Reste nach einem Druck: 0,4 bis über 0,5 mm
    MIN_BLOB_TOL = .08
    # Der Assistent misst mit geheiztem Bett: Das Bett wärmt die induktive
    # Probe durch, der Abstand Probe/Kontakt sinkt dabei (gemessen: 0,07 mm
    # in 30 min bei 65 °C, sauberer Düse und fester Düsentemperatur). Kalt
    # kalibriert läge jeder durchgewärmte Druckstart unter dem Sollwert -
    # dieselbe Richtung wie Filament an der Düse. Warm kalibriert liegt ein
    # kälterer Start darüber, und das löst nie aus
    WIZARD_BED_TEMP = 60
    def _wait_release(self, gcmd, max_wait, settle=0.):
        self.toolhead.wait_moves()
        start = self.reactor.monotonic()
        free_since = None
        while 1:
            pt, triggered = self._query()
            now = self.reactor.monotonic()
            if triggered:
                free_since = None
            elif free_since is None:
                free_since = now
            if free_since is not None and now - free_since >= settle:
                return free_since - start
            if now - start > max_wait + settle:
                raise gcmd.error("Wägezelle nach %.1f s immer noch"
                                 " ausgelöst - liegt die Düse auf (Filament"
                                 " an der Düse?)" % (max_wait,))
            self.reactor.pause(now + self.LOADCELL_POLL)
    def _lift_to(self, z):
        if self.toolhead.get_position()[2] < z:
            self.toolhead.manual_move([None, None, z], self.lift_speed)
    def _tap(self, gcmd, speed, max_overtravel):
        # Düse von der aktuellen Position auf die Wägezelle
        phoming = self.printer.lookup_object('homing')
        pos = self.toolhead.get_position()
        start_z = pos[2]
        pos[2] = self._z_min()
        trig = phoming.probing_move(self.z_endstop, pos, speed)
        halt = self.toolhead.get_position()[2]
        v_trig = trigger_speed(start_z - trig[2], speed, self._z_accel())
        overtravel = trig[2] - halt
        if overtravel > max_overtravel:
            self.toolhead.manual_move([None, None, trig[2] + 2.], 5.)
            raise gcmd.error("Überfahrweg %.3f mm > MAX_OVERTRAVEL=%.3f -"
                             " Abbruch" % (overtravel, max_overtravel))
        return trig[2], overtravel, v_trig
    def _probe_at(self, gcmd, x, y):
        # Induktive Probe an Bettposition x,y (Probe-Koordinaten), liefert
        # die geschätzte Kontakthöhe (bed_z) wie PROBE
        probe, _ = self._probe()
        px, py, pz = probe.get_offsets()
        self._lift_to(self.safe_z)
        self.toolhead.manual_move([x - px, y - py, None], self.travel_speed)
        return probe_mod.run_single_probe(probe, gcmd).bed_z
    # Z-Homing
    def cmd_LOADCELL_HOME(self, gcmd):
        th = self.toolhead
        kin = th.get_kinematics()
        eventtime = self.reactor.monotonic()
        homed = th.get_status(eventtime)['homed_axes']
        if 'x' not in homed or 'y' not in homed:
            raise gcmd.error("LOADCELL_HOME: erst X und Y homen")
        self.z_precise = False
        coarse_speed = gcmd.get_float('COARSE_SPEED', self.coarse_speed,
                                      above=0.)
        speed = gcmd.get_float('SPEED', self.home_speed, above=0.)
        clearance = gcmd.get_float('CLEARANCE', self.home_clearance,
                                   minval=0.)
        rough = gcmd.get_int('ROUGH', 0 if self.home_precise else 1,
                             minval=0, maxval=1)
        if not rough and not self.cleaning and self._nozzle_dirty():
            # Nach einem Druck hängt Filament an der Düse: erst reinigen
            gcmd.respond_info("LOADCELL_HOME: seit dem Druck nicht gereinigt"
                              " - reinige vor dem Antippen")
            if 'z' not in homed:
                self.gcode.run_script_from_command("LOADCELL_HOME ROUGH=1")
            self._run_clean()
            homed = self._homed()
        on_blob = gcmd.get('ON_BLOB', self.blob_mode).lower()
        if on_blob not in ('rough', 'clean', 'error'):
            raise gcmd.error("LOADCELL_HOME: ON_BLOB=rough|clean|error")
        clean = self._clean_macro() if (
            on_blob == 'clean' and self.auto_clean) else None
        gap = gcmd.get_float('GAP', self.probe_contact_gap)
        # Grenze für die Filament-Erkennung. Größer, wo das Modell unsicher
        # ist (kalte Düse unterhalb der kalibrierten Temperaturen)
        blob_tol = gcmd.get_float('BLOB_TOL', self.blob_tolerance, above=0.)
        # Untergrenze für den gemessenen Abstand Probe/Kontakt. Der
        # Erwartungswert hängt von der Düsentemperatur ab und wird erst bei
        # der Messung berechnet (beim Druckstart heizt die Düse gerade)
        modeled = (self.contact_gap is not None
                   and self.contact_gap_coeff is not None)
        min_gap, expected = gap, None
        max_slow = gcmd.get_float('MAX_SLOW_TRAVEL', self.max_slow_travel,
                                  above=0.)
        kstatus = kin.get_status(eventtime)
        z_min = kstatus['axis_minimum'][2]
        z_max = kstatus['axis_maximum'][2]
        pos_endstop = self._settings()['stepper_z']['position_endstop']
        probe, probe_endstop = self._probe()
        px, py, pz = probe.get_offsets()
        cx, cy = self.loadcell_xy
        phoming = self.printer.lookup_object('homing')
        try:
            # Ist Z schon bekannt und der Kopf tief: erst anheben
            pos = th.get_position()
            if 'z' in homed and pos[2] < self.safe_z:
                th.manual_move([None, None, self.safe_z], self.lift_speed)
            # Z gilt als unbekannt: Kopf "ganz oben" annehmen, damit die
            # Probe den gesamten Weg nach unten fahren darf
            pos = th.get_position()
            # Alter Nullpunkt, falls Z schon gehomt war (für home_shift)
            old_z = pos[2] if 'z' in homed else None
            pos[2] = z_max
            th.set_position(pos, homing_axes="z")
            # 1. Grob: induktive Probe über der Wägezelle, schnell
            th.manual_move([cx - px, cy - py, None], self.travel_speed)
            th.wait_moves()
            if probe_endstop.query_endstop(th.get_last_move_time()):
                raise gcmd.error("LOADCELL_HOME: Probe schon ausgelöst -"
                                 " Kopf zu tief, erst anheben")
            pos = th.get_position()
            pos[2] = z_min
            z_probe = phoming.probing_move(probe_endstop, pos,
                                           coarse_speed)[2]
            # Anheben für die XY-Fahrt, höchstens bis zur Starthöhe (z_max):
            # stand der Kopf schon knapp über der Zelle, wäre mehr ausserhalb
            # des Bereichs - und die Starthöhe war ja frei
            lift_z = min(z_probe + self.xy_lift, z_max)
            if modeled:
                expected = self._expected_gap(self._nozzle_temp())
                min_gap = max(gap, expected - blob_tol)
            if True:  # rough_shift wird auch für die Fehlerpfade gebraucht
                # Grob-Z aus der Probe (Filament an der Düse stört sie nicht):
                # Kontakt bei z_probe - erwarteter Abstand. Ohne Kalibrierung
                # nur die Untergrenze gap, die Düse steht dann eher höher
                rough_gap = expected if expected is not None else gap
                rough_shift = pos_endstop - (z_probe - rough_gap)
            if rough:
                self._set_rough_z(rough_shift)
                self.last_result.pop('probe_contact_gap', None)
                gcmd.respond_info("LOADCELL_HOME: grob über die Probe"
                                  " gehomt (ohne Wägezelle)")
                return
            # 2. Düse über die Zelle, knapp über erwarteten Kontakt
            th.manual_move([None, None, lift_z],
                           self.lift_speed)
            th.manual_move([cx, cy, None], self.travel_speed)
            start = z_probe - gap + clearance
            th.manual_move([None, None, start], 5.)
            try:
                self._wait_release(gcmd, self.release_timeout,
                                   self.LOADCELL_SETTLE)
            except self.printer.command_error as e:
                # Düse liegt schon an der Startposition auf
                th.manual_move([None, None, lift_z],
                               self.lift_speed)
                self._on_blob(gcmd, on_blob, clean, rough_shift, str(e))
                return
            # 3. Fein: Düse ganz langsam auf die Wägezelle
            pos = th.get_position()
            pos[2] = start - clearance - max_slow
            z_cell = phoming.probing_move(self.z_endstop, pos, speed)[2]
            if modeled:
                expected = self._expected_gap(self._nozzle_temp())
                min_gap = max(gap, expected - blob_tol)
            # Der Abstand Probe/Düsenkontakt ist mechanisch fest (nur
            # temperaturabhängig). Ist er kleiner als erwartet, hat etwas
            # anderes die Zelle zuerst berührt
            fresh = self._fresh_clean()
            if (z_probe - z_cell < min_gap and fresh is not None
                    and expected is not None and z_probe - z_cell
                    >= max(gap, expected - self.FRESH_BLOB_TOL)):
                # Gerade gereinigt (START_PRINT): knapp unter der Grenze ist
                # eher Drift des Abstands als Filament. Grob homen hieße
                # dann, Z um genau diese Differenz zu tief zu setzen
                gcmd.respond_info(
                    "LOADCELL_HOME: Abstand Probe/Kontakt %.3f mm knapp unter"
                    " %.3f mm, Düse aber vor %.0f s gereinigt - genaue"
                    " Messung gilt%s" % (z_probe - z_cell, min_gap, fresh,
                                          self._head_temp_info()))
            elif z_probe - z_cell < min_gap:
                th.manual_move([None, None, lift_z],
                               self.lift_speed)
                self._on_blob(gcmd, on_blob, clean, rough_shift,
                              "Abstand Probe/Kontakt %.3f mm, erwartet"
                              " mindestens %.3f mm%s" % (
                                  z_probe - z_cell, min_gap,
                                  self._head_temp_info()))
                return
            # Verschiebung gegenüber dem alten Nullpunkt (Schrittverlust?):
            # der Kontaktpunkt im alten Koordinatensystem minus position_endstop
            if old_z is not None:
                self.last_result['home_shift'] = (
                    z_cell - z_max + old_z - pos_endstop)
            else:
                self.last_result.pop('home_shift', None)
            # 4. Z so setzen, dass der Auslösepunkt = position_endstop ist
            pos = th.get_position()
            pos[2] += pos_endstop - z_cell
            th.set_position(pos, homing_axes="z")
            th.manual_move([None, None, pos[2] + self.safe_z],
                           self.lift_speed)
        except:
            kin.clear_homing_state("z")
            raise
        self.z_precise = True
        self.last_result['probe_contact_gap'] = z_probe - z_cell
        self.last_result['probe_contact_gap_temp'] = self._nozzle_temp()
        gcmd.respond_info(
            "LOADCELL_HOME: Probe bei %.4f, Wägezelle bei %.4f -> Abstand"
            " Probe/Kontakt %.4f mm (%s), langsame Anfahrt"
            " %.3f mm mit %.2f mm/s, Z=%.3f gesetzt%s"
            % (z_probe, z_cell, z_probe - z_cell,
               "erwartet %.3f bei %.0f °C" % (expected, self._nozzle_temp())
               if expected is not None else "mindestens %.3f" % (min_gap,),
               start - z_cell, speed, pos_endstop, self._head_temp_info()))
    def _head_temp_info(self):
        # Kopftemperatur (Sensor am Kopf-MCU, nahe der Probe): um zu sehen,
        # ob der Abstand Probe/Kontakt mit der Probe-Temperatur driftet
        sensor = self.printer.lookup_object(
            'temperature_sensor Toolhead_Temp', None)
        if sensor is None:
            return ""
        t = sensor.get_status(self.reactor.monotonic()).get('temperature')
        return " (Kopf %.1f °C)" % (t,) if t is not None else ""
    def _nozzle_temp(self):
        extruder = self.printer.lookup_object('extruder')
        return extruder.get_status(self.reactor.monotonic())['temperature']
    def _on_blob(self, gcmd, on_blob, clean, rough_shift, why):
        # Filament an der Düse: Die Wägezelle misst den Rest mit, die
        # induktive Probe nicht. Grob-Z aus Probe + Abstandsmodell ist daher
        # brauchbar (AUTO_Z_OFFSET misst Bett und Zelle ohnehin mit der Probe)
        self.last_result.pop('probe_contact_gap', None)
        if on_blob == 'error':
            raise gcmd.error("LOADCELL_HOME: %s - hängt Filament an der"
                             " Düse? Düse reinigen und erneut messen" % (why,))
        if on_blob == 'clean' and not self.cleaning:
            # Druckstart: nie grob weitermachen - ein Druck mit falschem
            # Nullpunkt hält nicht. Reinigen und genau neu messen, nach
            # MAX_BLOB_CLEANS Reinigungen abbrechen
            cleans = gcmd.get_int('CLEANS', 0, minval=0)
            if clean is None or cleans >= self.MAX_BLOB_CLEANS:
                raise gcmd.error(
                    "LOADCELL_HOME: %s - %s. Abbruch: ohne genauen"
                    " Nullpunkt hält der Druck nicht" % (why, (
                        "nach %d Reinigungen immer noch Filament an der Düse"
                        % (cleans,)) if clean is not None else
                        "Filament an der Düse, automatische Reinigung aus"))
            gcmd.respond_info("LOADCELL_HOME: %s - Filament an der Düse,"
                              " reinige (%d/%d)" % (why, cleans + 1,
                                                    self.MAX_BLOB_CLEANS))
            self._set_rough_z(rough_shift)
            self._run_clean()
            self.gcode.run_script_from_command(
                "LOADCELL_HOME ROUGH=0 ON_BLOB=clean CLEANS=%d" % (cleans + 1,))
            return
        self._set_rough_z(rough_shift)
        gcmd.respond_info("LOADCELL_HOME: %s - Filament an der Düse? Grob über"
                          " die Probe gehomt" % (why,))
    def _nozzle_dirty(self):
        # Seit dem Druckende nicht gereinigt - oder seit dem Klipper-Start
        # noch nie: das Merkmal übersteht keinen Neustart, der Zustand der
        # Düse ist dann unbekannt
        m = self._clean_macro()
        if m is None:
            return False
        st = m.get_status(self.reactor.monotonic())
        return bool(st.get('dirty', 0)) or st.get('last_clean', -1) < 0
    def _clean_macro(self):
        return self.printer.lookup_object('gcode_macro CLEAN_NOZZLE', None)
    def _expected_gap(self, temp):
        return self.contact_gap + self.contact_gap_coeff * (
            temp - self.contact_gap_temp)
    def _fresh_clean(self):
        # Sekunden seit der letzten Reinigung, wenn das höchstens
        # FRESH_CLEAN_AGE her ist, sonst None
        clean = self._clean_macro()
        if clean is None:
            return None
        age = self._clean_age(clean)
        return age if age is not None and age <= self.FRESH_CLEAN_AGE else None
    def _clean_age(self, clean):
        # Sekunden seit der letzten Reinigung, None = noch nie. Direkt nach
        # einer Reinigung nicht noch einmal reinigen (Schleife)
        last = clean.variables.get('last_clean', -1)
        if last < 0:
            return None
        now = self.toolhead.get_status(
            self.reactor.monotonic())['estimated_print_time']
        return now - last
    def _set_rough_z(self, shift):
        self.z_precise = False
        th = self.toolhead
        pos = th.get_position()
        pos[2] += shift
        th.set_position(pos, homing_axes="z")
        th.manual_move([None, None, pos[2] + self.safe_z], self.lift_speed)
    def _run_clean(self):
        # Doppelt wischen (zähes Filament wie PETG geht nicht immer beim
        # ersten Mal ab). Nur das Wischen, nicht CLEAN_NOZZLE: das beginnt mit _CG28, und
        # LOADCELL_HOME läuft oft gerade aus _CG28 heraus (START_PRINT) -
        # Klipper bricht rekursive Makros ab. Das Wischen homt am Ende mit
        # LOADCELL_HOME AUTO_CLEAN=0 neu
        wipe = self.printer.lookup_object('gcode_macro _CLEAN_NOZZLE_WIPE',
                                          None)
        self.cleaning = True
        try:
            # Vor dem ersten QGL kann die Gantry schief stehen, dann stimmt
            # die Wischhöhe nicht. QGL misst mit der induktiven Probe,
            # danach grob neu homen
            qgl = self.printer.lookup_object('quad_gantry_level', None)
            if qgl is not None and not qgl.get_status(
                    self.reactor.monotonic()).get('applied'):
                self.gcode.run_script_from_command(
                    "QUAD_GANTRY_LEVEL\nLOADCELL_HOME ROUGH=1")
            try:
                self.gcode.run_script_from_command(
                    "_CLEAN_NOZZLE_WIPE PASSES=2" if wipe is not None
                    else "CLEAN_NOZZLE MAX_AGE=0")
            except self.printer.command_error as e:
                # Nach dem Wischen noch nicht sauber (z.B. bei 150 °C
                # nachgelaufen und hart geworden): grob über die Probe homen
                # statt abbrechen. QGL und Mesh messen mit der Probe, die
                # Düse zählt erst bei AUTO_Z_OFFSET nach der Reinigung bei
                # Drucktemperatur (START_PRINT), und dort wird geprüft
                self.gcode.respond_info(
                    "LOADCELL_HOME: %s - weiter mit grobem Homing über die"
                    " Probe" % (e,))
                self.gcode.run_script_from_command(
                    "LOADCELL_HOME ROUGH=1")
        finally:
            self.cleaning = False
    def cmd__CLEAN_MOVE(self, gcmd):
        # Wipe moves at the cleaning station: in machine coordinates, so the
        # depth in the pad depends only on the Z homing. With G1 the bed mesh
        # (clamped to its nearest edge point, the station is outside it) and
        # the gcode offset shifted the depth from print to print
        if 'z' not in self._homed():
            raise gcmd.error("_CLEAN_MOVE: home Z first")
        coord = [gcmd.get_float(a, None) for a in 'XYZ']
        speed = gcmd.get_float('F', 1200., above=0.) / 60.
        self.toolhead.manual_move(coord, speed)
    # Automatischer Z-Offset
    def cmd_AUTO_Z_OFFSET(self, gcmd):
        homed = self._homed()
        if 'x' not in homed or 'y' not in homed:
            self.gcode.run_script_from_command("G28")
        self.gcode.run_script_from_command("SET_GCODE_OFFSET Z=0")
        self.last_offset = None
        self.filament_adjust = 0.
        # Düse frisch auf die Zelle = Z-Referenz (über homing_override,
        # damit dessen Anheben danach gleich bleibt)
        # Bei Filament an der Düse hier reinigen (direkt vor der Messung),
        # beim normalen G28 nicht
        self.blob_mode, self.home_precise = 'clean', True
        try:
            self.gcode.run_script_from_command("G28 Z")
        finally:
            self.blob_mode, self.home_precise = 'rough', False
        probe, _ = self._probe()
        px, py, pz = probe.get_offsets()
        cx, cy = self.loadcell_xy
        bx, by = self.bed_xy
        sensor_z = self._probe_at(gcmd, cx, cy)
        bed_z = self._probe_at(gcmd, bx, by)
        self._lift_to(self.safe_z)
        endstop_z = self._settings()['stepper_z']['position_endstop']
        corr = self.z_correction
        # Bettoberfläche in Maschinen-Z
        offset = bed_z - sensor_z + endstop_z - corr
        self.last_result.update({'bed_z': bed_z, 'sensor_z': sensor_z,
                                 'offset': offset})
        msg = ("Bett=%.4f - Sensor=%.4f + Endstop=%.4f - Korrektur=%.4f ->"
               " Z-Offset=%.4f" % (bed_z, sensor_z, endstop_z, corr, offset))
        max_offset = gcmd.get_float('MAX_OFFSET', self.max_offset, above=0.)
        if abs(offset) > max_offset:
            raise gcmd.error("AUTO_Z_OFFSET: Offset außerhalb +/-%.2f: %s"
                             % (max_offset, msg))
        self.gcode.run_script_from_command("SET_GCODE_OFFSET Z=%.6f"
                                           % (offset,))
        self.last_offset = offset
        gcmd.respond_info("AUTO_Z_OFFSET: " + msg)
    def cmd_BED_SOAK_WAIT(self, gcmd):
        # Misst mit der Probe den Unterschied Bett/Zelle (dieselben Stellen
        # wie AUTO_Z_OFFSET, je zweimal) und wartet, bis er sich kaum noch
        # ändert. Braucht nur grobes Z: es zählt die Differenz
        rate = gcmd.get_float('RATE', self.soak_rate, above=0.)
        interval = gcmd.get_float('INTERVAL', self.soak_interval, minval=0.)
        window = gcmd.get_float('WINDOW', self.soak_window, minval=30.)
        max_wait = gcmd.get_float('MAX_WAIT', self.soak_max_wait, minval=0.)
        # TIMEOUT_OK=1: nach MAX_WAIT weitermachen statt abbrechen (Messreihen)
        timeout_ok = gcmd.get_int('TIMEOUT_OK', 0, minval=0, maxval=1)
        if not max_wait:
            return
        if set('xyz') - set(self._homed()):
            self.gcode.run_script_from_command("G28")
        cx, cy = self.loadcell_xy
        bx, by = self.bed_xy
        def measure():
            d = 0.
            for i in range(2):
                sensor_z = self._probe_at(gcmd, cx, cy)
                d += self._probe_at(gcmd, bx, by) - sensor_z
            self._lift_to(self.safe_z)
            self.toolhead.wait_moves()
            return d / 2., self.reactor.monotonic()
        def slope(pts):
            # Steigung der Ausgleichsgeraden in mm/min
            n = float(len(pts))
            mt = sum(t for t, d in pts) / n
            md = sum(d for t, d in pts) / n
            return (sum((t - mt) * (d - md) for t, d in pts)
                    / sum((t - mt) ** 2 for t, d in pts) * 60.)
        d, t = measure()
        start = t
        points = [(t, d)]
        passed = 0
        while True:
            self.gcode.run_script_from_command(
                "M117 Bett setzt sich...\nG4 P%d" % (interval * 1000.,))
            d, t = measure()
            points.append((t, d))
            waited = t - start
            # Fenster: ab dem jüngsten Wert, der mindestens window zurückliegt
            old = [i for i, p in enumerate(points) if t - p[0] >= window]
            change = None
            if old:
                points = points[old[-1]:]
                if len(points) >= 3:
                    change = slope(points)
            # Zwei bestandene Prüfungen in Folge: bei so vielen Prüfungen
            # unterschreitet sonst leicht ein zufällig günstiger Wert die
            # Grenze
            passed = (passed + 1 if change is not None
                      and abs(change) <= rate else 0)
            if passed >= 2:
                gcmd.respond_info(
                    "BED_SOAK_WAIT: Bett stabil nach %.0f s (%+.4f mm/min,"
                    " Grenze %.4f)" % (waited, change, rate))
                return
            info = ("%+.4f mm/min" % (change,) if change is not None
                    else "sammle Messwerte")
            if waited >= max_wait:
                msg = ("BED_SOAK_WAIT: Bett nach %.0f s nicht stabil (%s,"
                       " Grenze %.4f)" % (waited, info, rate))
                if timeout_ok:
                    gcmd.respond_info(msg + " - weiter")
                    return
                raise gcmd.error(msg + " - Abbruch. Länger warten:"
                                 " soak_max_wait, überspringen: START_PRINT"
                                 " SOAK=0")
            gcmd.respond_info("BED_SOAK_WAIT: Bett/Zelle %.4f mm, %s nach"
                              " %.0f s - warte weiter" % (d, info, waited))
    def cmd_AUTO_Z_OFFSET_SAVE_CORRECTION(self, gcmd):
        # Nur der Babystep zählt (homing_origin), nicht die G-Code-Höhe -
        # sonst wäre der Befehl nach einem Druck (Kopf z.B. auf Z25)
        # unbrauchbar
        if self.last_offset is None:
            raise gcmd.error("AUTO_Z_OFFSET_SAVE_CORRECTION: run AUTO_Z_OFFSET"
                             " first (since the last restart)")
        gcode_move = self.printer.lookup_object('gcode_move')
        origin_z = gcode_move.get_status(
            self.reactor.monotonic())['homing_origin'].z
        # What the filament profile set via FILAMENT_Z_ADJUST is not a
        # babystep
        delta = origin_z - self.last_offset - self.filament_adjust
        old = self.z_correction
        if abs(delta) < .0005:
            # Nothing changed: do not schedule a SAVE_CONFIG (it restarts
            # Klipper after the print)
            gcmd.respond_info(
                "AUTO_Z_OFFSET: no babystep since the last measurement,"
                " correction stays at %.4f. Nothing to save." % (old,))
            return
        self.z_correction = old - delta
        self.last_offset = origin_z - self.filament_adjust
        configfile = self.printer.lookup_object('configfile')
        configfile.set(self.name, 'z_correction', "%.4f" % (self.z_correction,))
        stats = self.printer.lookup_object('print_stats').get_status(
            self.reactor.monotonic())
        if stats['state'] in ('printing', 'paused'):
            gcmd.respond_info(
                "AUTO_Z_OFFSET: babystep %+.4f -> correction %.4f -> %.4f."
                " Will be saved after the print." % (delta, old,
                                                     self.z_correction))
            self.gcode.run_script_from_command("SAVE_CONFIG_AFTER_PRINT")
        else:
            gcmd.respond_info(
                "AUTO_Z_OFFSET: babystep %+.4f -> correction %.4f -> %.4f."
                " Use SAVE_CONFIG to keep it." % (delta, old,
                                                  self.z_correction))
    def cmd_FILAMENT_Z_ADJUST(self, gcmd):
        # Für den Filament-Start-G-Code im Slicer statt SET_GCODE_OFFSET
        # Z_ADJUST: absolut, wiederholbar, und AUTO_Z_OFFSET_SAVE_CORRECTION
        # rechnet es heraus. END_PRINT/CANCEL_PRINT setzen sie mit Z=0 MOVE=0
        # zurück
        z = gcmd.get_float('Z', minval=-1., maxval=1.)
        move = gcmd.get_int('MOVE', 1, minval=0, maxval=1)
        delta = z - self.filament_adjust
        if delta:
            self.gcode.run_script_from_command(
                "SET_GCODE_OFFSET Z_ADJUST=%.6f MOVE=%d" % (delta, move))
        self.filament_adjust = z
        gcmd.respond_info("FILAMENT_Z_ADJUST: Filament-Anpassung %+.3f mm"
                          % (z,))
    def cmd_LOADCELL_WAIT_RELEASE(self, gcmd):
        # Wartet nach Bewegungsende, bis der Sensor frei meldet - Fehler nach
        # TIMEOUT. Ersetzt ein starres G4 nach dem Antippen.
        timeout = gcmd.get_float('TIMEOUT', 5., above=0.)
        waited = self._wait_release(gcmd, timeout)
        if gcmd.get_int('VERBOSE', 0):
            gcmd.respond_info("LOADCELL_WAIT_RELEASE: frei nach %.3f s"
                              % (waited,))
    # Messwerkzeuge
    def cmd_RETRACT_TIME(self, gcmd):
        dist = gcmd.get_float('DIST', 10., above=0.)
        speed = gcmd.get_float('SPEED', 15., above=0.)
        accel = gcmd.get_float('ACCEL', self._z_accel(), above=0.)
        t = move_time(dist, speed, accel)
        gcmd.respond_info("RETRACT_TIME: %.2f mm mit %.1f mm/s (accel %.0f)"
                          " dauert %.3f s" % (dist, speed, accel, t))
    def cmd_LOADCELL_ACCURACY(self, gcmd):
        self._check_homed(gcmd)
        x = gcmd.get_float('X', self.loadcell_xy[0])
        y = gcmd.get_float('Y', self.loadcell_xy[1])
        samples = gcmd.get_int('SAMPLES', 10, minval=2)
        speed = gcmd.get_float('SPEED', self.home_speed, above=0.)
        retract = gcmd.get_float('RETRACT', 1., above=0.)
        lift_speed = gcmd.get_float('LIFT_SPEED', self.lift_speed, above=0.)
        max_wait = gcmd.get_float('MAX_WAIT', 10., above=0.)
        max_overtravel = gcmd.get_float('MAX_OVERTRAVEL', .3, above=0.)
        self._lift_to(self.safe_z)
        self.toolhead.manual_move([x, y, None], self.travel_speed)
        trigs, overs, waits, vtrigs = [], [], [], []
        for i in range(samples):
            waits.append(self._wait_release(gcmd, max_wait))
            z, over, v_trig = self._tap(gcmd, speed, max_overtravel)
            trigs.append(z)
            overs.append(over)
            if i:
                # erste Anfahrt startet von safe_z, nicht vom Rückzug
                vtrigs.append(v_trig)
            gcmd.respond_info("loadcell #%d: z=%.6f (gewartet %.3f s,"
                              " Überfahrweg %.3f, v_trig %.1f)"
                              % (i + 1, z, waits[-1], over, v_trig))
            self.toolhead.manual_move([None, None, z + retract], lift_speed)
        self.toolhead.manual_move([None, None, max(trigs) + self.safe_z],
                                  lift_speed)
        mn, mx, rng, avg, med, sd = stats(trigs)
        self.last_result['loadcell_accuracy'] = {
            'speed': speed, 'retract': retract, 'range': rng, 'stddev': sd,
            'average': avg, 'samples': trigs, 'waits': waits}
        gcmd.respond_info(
            "LOADCELL_ACCURACY SPEED=%.2f RETRACT=%.1f LIFT_SPEED=%.1f"
            " SAMPLES=%d: max %.6f, min %.6f, range %.6f, average %.6f,"
            " median %.6f, standard deviation %.6f | Überfahrweg max %.3f |"
            " Warten auf Freigabe max %.3f s | Auslösegeschwindigkeit"
            " %.2f mm/s"
            % (speed, retract, lift_speed, samples, mx, mn, rng, avg, med,
               sd, max(overs), max(waits), min(vtrigs)))
    def cmd_LOADCELL_RELEASE_TIME(self, gcmd):
        self._check_homed(gcmd)
        x = gcmd.get_float('X', self.loadcell_xy[0])
        y = gcmd.get_float('Y', self.loadcell_xy[1])
        speed = gcmd.get_float('SPEED', 1., above=0.)
        retract = gcmd.get_float('RETRACT', 2., above=0.)
        lift_speed = gcmd.get_float('LIFT_SPEED', self.lift_speed, above=0.)
        repeat = gcmd.get_int('REPEAT', 3, minval=1)
        max_wait = gcmd.get_float('MAX_WAIT', 10., above=0.)
        max_overtravel = gcmd.get_float('MAX_OVERTRAVEL', .3, above=0.)
        accel = self._z_accel()
        duration = move_time(retract, lift_speed, accel)
        self._lift_to(self.safe_z)
        self.toolhead.manual_move([x, y, None], self.travel_speed)
        times = []
        for i in range(repeat):
            self._wait_release(gcmd, max_wait)
            z, over, v_trig = self._tap(gcmd, speed, max_overtravel)
            self.toolhead.manual_move([None, None, z + retract], lift_speed)
            end_pt = self.toolhead.get_last_move_time()
            start_pt = end_pt - duration
            polls = 0
            while 1:
                pt, triggered = self._query()
                polls += 1
                if not triggered:
                    break
                if pt > end_pt + max_wait:
                    raise gcmd.error("Wägezelle nach %.1f s immer noch"
                                     " ausgelöst" % (max_wait,))
                self.reactor.pause(self.reactor.monotonic()
                                   + self.LOADCELL_POLL)
            rel = pt - start_pt
            times.append(rel)
            if pt <= end_pt:
                where = "während des Rückzugs nach %.3f mm" % (
                    move_dist_at(rel, retract, lift_speed, accel),)
            else:
                where = "%.3f s nach Ende des Rückzugs" % (pt - end_pt,)
            gcmd.respond_info(
                "LOADCELL_RELEASE_TIME #%d: getippt bei Z=%.4f (Überfahrweg"
                " %.3f), Rückzug %.1f mm mit %.1f mm/s dauert %.3f s, frei"
                " %.3f s nach Rückzugsbeginn = %s (%d Abfragen)"
                % (i + 1, z, over, retract, lift_speed, duration, rel, where,
                   polls))
            self.toolhead.manual_move([None, None, z + self.safe_z],
                                      lift_speed)
        self.last_result['release_time_max'] = max(times)
    def cmd_PROBE_OVERTRAVEL(self, gcmd):
        # Probing-Fahrt mit dem [probe]-Endstop an der aktuellen XY-Position,
        # meldet den Abstand zwischen Auslöse- und Halteposition
        self._check_homed(gcmd)
        speed = gcmd.get_float('SPEED', 5., above=0.)
        retract = gcmd.get_float('RETRACT', 5., above=0.)
        lift_speed = gcmd.get_float('LIFT_SPEED', 25., above=0.)
        probe, endstop = self._probe()
        phoming = self.printer.lookup_object('homing')
        pos = self.toolhead.get_position()
        start_z = pos[2]
        pos[2] = self._z_min()
        trig = phoming.probing_move(endstop, pos, speed)
        halt = self.toolhead.get_position()[2]
        v_trig = trigger_speed(start_z - trig[2], speed, self._z_accel())
        self.toolhead.manual_move([None, None, trig[2] + retract], lift_speed)
        self.last_result['probe_overtravel'] = trig[2] - halt
        gcmd.respond_info("PROBE_OVERTRAVEL SPEED=%.1f: ausgelöst bei Z=%.4f,"
                          " gehalten bei Z=%.4f, Nachlauf %.4f mm"
                          " (v_trig %.1f mm/s)"
                          % (speed, trig[2], halt, trig[2] - halt, v_trig))

    # ------------------------------------------------------------------
    # Kalibrierungs-Assistent
    # ------------------------------------------------------------------
    # Grenzen der automatischen Messreihen (aus der Testreihe am
    # Referenzgerät): induktive Probe nie >= 70 mm/s (Z verliert Schritte),
    # Wägezelle nie schneller als 1 mm/s (reagiert ~0,15 s verzögert, die
    # Düse drückt sonst zu weit nach)
    PROBE_SPEEDS = (10., 20., 30., 50.)
    PROBE_RETRACTS = (2., 5., 10.)
    PROBE_MAX_OVERTRAVEL = .15
    # gut genug: unter dieser Standardabweichung gewinnt die schnellste
    # Einstellung (Zeit pro Messung), nicht die genaueste
    PROBE_TARGET_SD = .002
    # Leerlauf-Timeout während des Assistenten (Wartezeit auf den Nutzer,
    # z.B. Papiertest bei heißer Düse)
    WIZARD_IDLE_TIMEOUT = 1800.
    # Schrittverlust erkennen: ein Z-Vollschritt sind beim SV08 0,03 mm, ein
    # abgewürgter Motor springt meist um 4 Vollschritte (0,12 mm). Rauschen und
    # Wärmedrift der Probe liegen bei ~0,01 mm
    DRIFT_LIMIT = .05
    LOADCELL_SPEEDS = (.1, .25, .5, 1.)
    LOADCELL_TARGET_RANGE = .01
    def _prompt(self, title, lines, buttons=(), footer=()):
        r = self.gcode.respond_raw
        r("// action:prompt_end")
        r("// action:prompt_begin %s" % (title,))
        for line in lines:
            r("// action:prompt_text %s" % (line,))
        for label, cmd, color in buttons:
            r("// action:prompt_button %s|%s|%s" % (label, cmd, color))
        for label, cmd, color in footer:
            r("// action:prompt_footer_button %s|%s|%s" % (label, cmd, color))
        r("// action:prompt_show")
    def _prompt_end(self):
        self.gcode.respond_raw("// action:prompt_end")
    def _next(self, title, lines, step, label="Weiter"):
        self._prompt(title, lines,
                     [(label, "CALIBRATE_SV08 STEP=%s" % (step,), "primary")],
                     [("Abbrechen", "CALIBRATE_SV08 STEP=CANCEL", "error")])
    def _run(self, script):
        self.gcode.run_script_from_command(script)
    def _set(self, section, option, value):
        self.printer.lookup_object('configfile').set(section, option, value)
        self.wizard.setdefault('saved', []).append(
            "[%s] %s = %s" % (section, option, value))
    def _ensure_leveled(self):
        homed = self._homed()
        if 'x' not in homed or 'y' not in homed or 'z' not in homed:
            self._run("G28")
        qgl = self.printer.lookup_object('quad_gantry_level', None)
        if qgl is not None and not qgl.get_status(
                self.reactor.monotonic()).get('applied'):
            self._run("QUAD_GANTRY_LEVEL")
            self._run("G28 Z")
    def _probe_series(self, speed, retract, samples, lift_speed=25.):
        # Induktive Probe an der aktuellen XY-Position, wie PROBE_ACCURACY,
        # zusätzlich mit Nachlauf (Auslöse- minus Halteposition)
        probe, endstop = self._probe()
        phoming = self.printer.lookup_object('homing')
        trigs, overs = [], []
        for i in range(samples):
            pos = self.toolhead.get_position()
            pos[2] = self._z_min()
            trig = phoming.probing_move(endstop, pos, speed)[2]
            overs.append(trig - self.toolhead.get_position()[2])
            trigs.append(trig)
            self.toolhead.manual_move([None, None, trig + retract],
                                      lift_speed)
        return trigs, overs
    def _goto_bed_point(self, z=10.):
        probe, _ = self._probe()
        px, py, pz = probe.get_offsets()
        self._lift_to(z)
        self.toolhead.manual_move([self.bed_xy[0] - px, self.bed_xy[1] - py,
                                   None], self.travel_speed)
        self.toolhead.manual_move([None, None, z], self.lift_speed)
    def cmd_CALIBRATE_SV08(self, gcmd):
        step = gcmd.get('STEP', 'START').upper()
        if 'TEMP' in gcmd.get_command_parameters():
            self.wizard['temp'] = gcmd.get_int('TEMP', 220, minval=150,
                                               maxval=300)
        if 'BED' in gcmd.get_command_parameters():
            self.wizard['bed'] = gcmd.get_int('BED', self.WIZARD_BED_TEMP,
                                              minval=0, maxval=110)
        handler = getattr(self, '_wz_' + step.lower(), None)
        if handler is None:
            raise gcmd.error("CALIBRATE_SV08: unbekannter Schritt %s" % step)
        try:
            handler(gcmd)
        except self.printer.command_error as e:
            self._prompt("SV08 Kalibrierung - Fehler",
                         ["Schritt %s fehlgeschlagen:" % (step,), str(e)],
                         [("Schritt wiederholen",
                           "CALIBRATE_SV08 STEP=%s" % (step,), "warning")],
                         [("Abbrechen", "CALIBRATE_SV08 STEP=CANCEL",
                           "error")])
            raise
    def _wz_start(self, gcmd):
        self.wizard = {'temp': self.wizard.get('temp', 220),
                       'bed': self.wizard.get('bed', self.WIZARD_BED_TEMP)}
        idle = self.printer.lookup_object('idle_timeout', None)
        if idle is not None:
            self.wizard['idle_timeout'] = idle.idle_timeout
            self._run("SET_IDLE_TIMEOUT TIMEOUT=%d" % (self.WIZARD_IDLE_TIMEOUT,))
        self._next("SV08 Kalibrierung", [
            "Der Assistent misst deinen Drucker ein und speichert die Werte"
            " am Ende per SAVE_CONFIG:",
            "1. Sensor-Check  2. Homing + QGL  3. Messreihe induktive Probe"
            "  4. Messreihe Wägezelle  5. Düse reinigen + heizen"
            " (%d °C)  6. Z-Nullpunkt  7. Papiertest  8. Input Shaper"
            % (self.wizard['temp'],),
            "Dauer ca. 60 Minuten. Bett leer räumen, Düse sauber, ein"
            " Blatt Papier bereitlegen. Das Bett heizt dabei auf %d °C."
            % (self.wizard['bed'],),
            "Andere Temperaturen: CALIBRATE_SV08 TEMP=240 BED=80"], 'SENSOR',
            "Start")
    def _restore_idle_timeout(self):
        if 'idle_timeout' in self.wizard:
            self._run("SET_IDLE_TIMEOUT TIMEOUT=%d"
                      % (self.wizard.pop('idle_timeout'),))
    def _wz_cancel(self, gcmd):
        self._prompt_end()
        self._restore_idle_timeout()
        self._run("TURN_OFF_HEATERS")
        gcmd.respond_info("CALIBRATE_SV08 abgebrochen. Bereits übernommene"
                          " Werte werden erst mit SAVE_CONFIG gespeichert.")
    # 1. Sensor-Check
    def _wz_sensor(self, gcmd):
        _, triggered = self._query()
        probe, endstop = self._probe()
        p_trig = endstop.query_endstop(self.toolhead.get_last_move_time())
        if triggered:
            raise gcmd.error("Wägezelle meldet ohne Berührung 'ausgelöst' -"
                             " Pin/Polarität ([stepper_z] endstop_pin) prüfen"
                             " oder Düse liegt auf der Zelle")
        if p_trig:
            raise gcmd.error("Induktive Probe meldet 'ausgelöst' - Kopf zu"
                             " tief oder Probe defekt")
        self._prompt("1. Sensor-Check", [
            "Wägezelle und Probe melden in Ruhe 'frei'.",
            "Drücke jetzt die Wägezelle hinten rechts (der Stift, auf den die"
            " Düse beim Homing drückt) mit dem Finger, halte sie gedrückt und"
            " klicke dabei auf 'Jetzt gedrückt'."],
            [("Jetzt gedrückt", "CALIBRATE_SV08 STEP=SENSOR_PRESSED",
              "primary")],
            [("Abbrechen", "CALIBRATE_SV08 STEP=CANCEL", "error")])
    def _wz_sensor_pressed(self, gcmd):
        _, triggered = self._query()
        if not triggered:
            self._prompt("1. Sensor-Check", [
                "Die Wägezelle hat NICHT ausgelöst.",
                "Fester drücken und nochmal versuchen. Bleibt es so: Kabel"
                " und [stepper_z] endstop_pin (^!PE12) prüfen."],
                [("Nochmal", "CALIBRATE_SV08 STEP=SENSOR_PRESSED",
                  "warning")],
                [("Abbrechen", "CALIBRATE_SV08 STEP=CANCEL", "error")])
            return
        self._next("1. Sensor-Check", [
            "Wägezelle funktioniert.",
            "Weiter: Homing und QGL. Der Drucker bewegt sich jetzt - Hände"
            " weg."], 'HOME')
    # 2. Homing + QGL
    def _wz_home(self, gcmd):
        self._prompt_end()
        # Bett schon jetzt heizen (ohne zu warten): bis zur Messung des
        # Abstands Probe/Kontakt ist die Probe dann durchgewärmt
        self._run("M140 S%d" % (self.wizard['bed'],))
        self._run("G28")
        self._run("QUAD_GANTRY_LEVEL")
        self._run("G28 Z")
        self._next("2. Homing + QGL", [
            "Erledigt.",
            "Weiter: Messreihe der induktiven Probe (Geschwindigkeit x"
            " Rückzug, ca. 5-8 Minuten)."], 'PROBE_TUNE')
    # 3. Messreihe induktive Probe
    def _wz_probe_tune(self, gcmd):
        self._prompt_end()
        self._ensure_leveled()
        accel = self._z_accel()
        vmax = self._settings()['printer'].get('max_z_velocity', 100.)
        self._goto_bed_point()
        # Nachlauf je Geschwindigkeit -> Obergrenze
        cap = 0.
        for v in self.PROBE_SPEEDS:
            if v > vmax:
                break
            self.toolhead.manual_move([None, None, 10.], self.lift_speed)
            trigs, overs = self._probe_series(v, 5., 1)
            gcmd.respond_info("Probe-Nachlauf bei %.0f mm/s: %.4f mm"
                              % (v, overs[0]))
            if overs[0] > self.PROBE_MAX_OVERTRAVEL:
                break
            cap = v
        if not cap:
            raise gcmd.error("Probe läuft schon bei %.0f mm/s zu weit nach"
                             % (self.PROBE_SPEEDS[0],))
        def reference():
            self.toolhead.manual_move([None, None, 10.], self.lift_speed)
            t, o = self._probe_series(5., 5., 3)
            return sum(t) / len(t)
        ref = reference()
        results = []
        stop = False
        for v in self.PROBE_SPEEDS:
            if v > cap or stop:
                break
            for r in self.PROBE_RETRACTS:
                if trigger_speed(r, v, accel) < .95 * v:
                    gcmd.respond_info("%.0f mm/s mit %.0f mm Rückzug"
                                      " übersprungen (wird nicht erreicht)"
                                      % (v, r))
                    continue
                self.toolhead.manual_move([None, None, 10.], self.lift_speed)
                trigs, overs = self._probe_series(v, r, 10)
                mn, mx, rng, avg, med, sd = stats(trigs)
                results.append((sd, v, r, rng))
                gcmd.respond_info("Probe %.0f mm/s, Rückzug %.0f mm: range"
                                  " %.4f, stddev %.4f" % (v, r, rng, sd))
            drift = reference() - ref
            gcmd.respond_info("Drift-Check nach %.0f mm/s: %+.4f mm"
                              % (v, drift))
            if abs(drift) > self.DRIFT_LIMIT:
                # Z hat Schritte verloren: diese Geschwindigkeit verwerfen,
                # neu homen + leveln, nicht schneller testen
                results = [x for x in results if x[1] < v]
                self._run("M84")
                self._ensure_leveled()
                self._goto_bed_point()
                stop = True
        if not results:
            raise gcmd.error("Keine brauchbare Probe-Einstellung gefunden")
        # Zeit pro Messung: Rückzug hoch (lift_speed 25) und wieder runter
        def cycle(x):
            return x[2] / x[1] + x[2] / 25.
        good = [x for x in results if x[0] <= self.PROBE_TARGET_SD]
        if good:
            sd, v, r, rng = min(good, key=cycle)
        else:
            sd, v, r, rng = min(results)
        self._set('probe', 'speed', "%.0f" % (v,))
        self._set('probe', 'sample_retract_dist', "%.0f" % (r,))
        # Mesh: zwischen den Punkten auf Auslösehöhe + Rückzug, damit jeder
        # Punkt mit demselben Anfahrweg misst wie die Messreihe
        pz = self._probe()[0].get_offsets()[2]
        if self.printer.lookup_object('bed_mesh', None) is not None:
            self._set('bed_mesh', 'horizontal_move_z',
                      "%.0f" % (math.ceil(pz + r),))
        self.wizard['probe'] = (v, r, rng, sd)
        self._next("3. Messreihe induktive Probe", [
            "Bester Wert: %.0f mm/s mit %.0f mm Rückzug (range %.4f, stddev"
            " %.4f mm). Wird mit SAVE_CONFIG gespeichert." % (v, r, rng, sd),
            "Weiter: Messreihe der Wägezelle (ca. 5 Minuten)."],
            'LOADCELL_TUNE')
    # 4. Messreihe Wägezelle
    def _wz_loadcell_tune(self, gcmd):
        self._prompt_end()
        self._ensure_leveled()
        cx, cy = self.loadcell_xy
        self._lift_to(self.safe_z)
        self.toolhead.manual_move([cx, cy, None], self.travel_speed)
        # einmal zügig aufsetzen, damit die langsamen Messungen nur 1 mm
        # Anfahrt haben
        self._wait_release(gcmd, 10., self.LOADCELL_SETTLE)
        z, over, vt = self._tap(gcmd, 1., .3)
        self.toolhead.manual_move([None, None, z + 1.], self.lift_speed)
        rows = []
        for v in self.LOADCELL_SPEEDS:
            trigs = []
            for i in range(8):
                self._wait_release(gcmd, 10., self.LOADCELL_SETTLE)
                z, over, vt = self._tap(gcmd, v, .3)
                trigs.append(z)
                self.toolhead.manual_move([None, None, z + 1.],
                                          self.lift_speed)
            mn, mx, rng, avg, med, sd = stats(trigs)
            rows.append((v, rng, sd, avg))
            gcmd.respond_info("Wägezelle %.2f mm/s: range %.4f, stddev %.4f,"
                              " Mittel %.4f" % (v, rng, sd, avg))
        # Verzögerung = Steigung der mittleren Auslösehöhe über der
        # Geschwindigkeit, Messtakt ~ range / v
        n = len(rows)
        mv = sum(r[0] for r in rows) / n
        ma = sum(r[3] for r in rows) / n
        slope = (sum((r[0] - mv) * (r[3] - ma) for r in rows)
                 / sum((r[0] - mv) ** 2 for r in rows))
        latency = -slope
        period = sorted(r[1] / r[0] for r in rows)[n // 2]
        # Gemessene Streuung UND Modell (Geschwindigkeit x Messtakt) müssen
        # passen: 8 Messungen können zufällig eng liegen
        ok = [r for r in rows if r[1] <= self.LOADCELL_TARGET_RANGE
              and r[0] * period <= self.LOADCELL_TARGET_RANGE]
        speed = max(r[0] for r in ok) if ok else self.LOADCELL_SPEEDS[0]
        # Abklingzeit
        self.toolhead.manual_move([None, None, self.toolhead.get_position()[2]
                                   + 4.], self.lift_speed)
        self._run("LOADCELL_RELEASE_TIME SPEED=0.5 RETRACT=2 REPEAT=3")
        release = self.last_result.get('release_time_max', 1.)
        timeout = max(2., 3. * release)
        self.home_speed = speed
        self.release_timeout = timeout
        self._set(self.name, 'home_speed', "%.2f" % (speed,))
        self._set(self.name, 'release_timeout', "%.1f" % (timeout,))
        self.wizard['loadcell'] = (speed, latency, period, release)
        self._next("4. Messreihe Wägezelle", [
            "Verzögerung ~%.2f s, Messtakt ~%.0f ms, Abklingzeit %.2f s."
            % (latency, period * 1000., release),
            "Feinannäherung: %.2f mm/s (Ziel: Streuung <= %.3f mm)."
            % (speed, self.LOADCELL_TARGET_RANGE),
            "Weiter: Abstand Probe/Kontakt heiß, warm und kalt messen"
            " (reinigen, abkühlen, wieder aufheizen, ca. 30 min)."], 'HEAT')
    # 5. Düse reinigen + heizen
    def _wz_heat(self, gcmd):
        self._prompt_end()
        self._ensure_leveled()
        if self.wizard['bed']:
            self._run("M190 S%d" % (self.wizard['bed'],))
        points = self.wizard['gap_points'] = []
        # Abstand Probe/Kontakt bei drei Temperaturen: heiß, warm, kalt.
        # Ergibt Bezugswert und Temperaturkoeffizient dieses Druckers.
        # Gemessen wird nur beim Abkühlen: beim Aufheizen läuft Filament nach.
        # Während der Messreihe gilt nur eine grobe Filament-Grenze, das alte
        # Modell kann für diesen Drucker noch falsch sein
        home = "LOADCELL_HOME ROUGH=0 ON_BLOB=error BLOB_TOL=%.3f" % (
            self.TAP_BLOB_TOL,)
        def clean_hot():
            # Reinigung bei Drucktemperatur wie in START_PRINT, endet mit
            # Homing: sonst hängt, was beim Aufheizen nachgelaufen ist, an
            # der Düse und verfälscht den Abstand
            self._run("M109 S%d" % (self.wizard['temp'],))
            if self.printer.lookup_object('gcode_macro CLEAN_NOZZLE', None):
                self._run("CLEAN_NOZZLE MAX_AGE=0")
                self._add_gap_point()
        def measure(n):
            while len(points) < n:
                self._run(home)
                self._add_gap_point()
        def cool_to(temp, hold):
            self._run("M104 S%.0f" % (hold,))
            self._run("M106 S255")
            self._run("M106 P1 S255")
            self._run("TEMPERATURE_WAIT SENSOR=extruder MAXIMUM=%.0f"
                      % (temp,))
            self._run("M106 S0")
            self._run("M106 P1 S0")
            if hold:
                self._run("M109 S%.0f" % (hold,))
        clean_hot()
        measure(self.GAP_SAMPLES)
        cool_to(self.GAP_WARM_TEMP, self.GAP_WARM_TEMP)
        measure(2 * self.GAP_SAMPLES)
        cool_to(self.GAP_COLD_TEMP, 0)
        measure(3 * self.GAP_SAMPLES)
        # Für den Z-Nullpunkt wieder heiß und sauber
        clean_hot()
        self._next("5. Düse heiß", [
            "Düse sauber und auf %d °C. Abstand Probe/Kontakt gemessen bei"
            " %s °C." % (self.wizard['temp'], ", ".join(
                "%.0f" % (t,) for t, g in points)),
            "Weiter: Z-Nullpunkt messen."], 'ZOFFSET')
    def _add_gap_point(self):
        r = self.last_result
        if 'probe_contact_gap' in r:
            self.wizard.setdefault('gap_points', []).append(
                (r['probe_contact_gap_temp'], r['probe_contact_gap']))
    def _fit_gap(self, gcmd):
        # Gerade gap = a + b * (T - Drucktemperatur) durch die Messpunkte
        pts = self.wizard.get('gap_points', [])
        tref = self.wizard['temp']
        temps = [t for t, g in pts]
        if len(pts) < 3 or max(temps) - min(temps) < self.GAP_MIN_SPAN:
            return None
        n = float(len(pts))
        mx = sum(t - tref for t, g in pts) / n
        my = sum(g for t, g in pts) / n
        b = (sum((t - tref - mx) * (g - my) for t, g in pts)
             / sum((t - tref - mx) ** 2 for t, g in pts))
        a = my - b * mx
        sd = math.sqrt(sum((g - a - b * (t - tref)) ** 2 for t, g in pts)
                       / max(1., n - 2.))
        return a, b, sd
    # 6. Z-Nullpunkt
    def _wz_zoffset(self, gcmd):
        self._prompt_end()
        self._ensure_leveled()
        self._run("AUTO_Z_OFFSET MAX_OFFSET=5")
        self._add_gap_point()
        fit = self._fit_gap(gcmd)
        gap = self.last_result.get('probe_contact_gap')
        if fit is not None and fit[1] <= 0.:
            a, b, sd = fit
            self.contact_gap, self.contact_gap_coeff = a, b
            self.contact_gap_temp = float(self.wizard['temp'])
            self.blob_tolerance = max(self.MIN_BLOB_TOL, round(5. * sd, 3))
            # Startpunkt der Feinannäherung: kleinster zu erwartender
            # Abstand (Düse bei 300 °C am längsten) mit Reserve
            self.probe_contact_gap = max(0., round(
                self._expected_gap(300.) - .1, 2))
            self._set(self.name, 'contact_gap', "%.4f" % (a,))
            self._set(self.name, 'contact_gap_temp', "%.0f"
                      % (self.contact_gap_temp,))
            self._set(self.name, 'contact_gap_coeff', "%.6f" % (b,))
            self._set(self.name, 'blob_tolerance', "%.3f"
                      % (self.blob_tolerance,))
            self._set(self.name, 'probe_contact_gap',
                      "%.2f" % (self.probe_contact_gap,))
            gcmd.respond_info(
                "Abstand Probe/Kontakt: %.4f mm bei %d °C, %.6f mm/K,"
                " Streuung %.4f mm -> Filament-Erkennung ab %.3f mm"
                " Abweichung" % (a, self.wizard['temp'], b, sd,
                                 self.blob_tolerance))
        elif gap is not None:
            # Ohne Temperaturmodell: nur Startpunkt, Filament-Erkennung
            # bleibt aus (vor dem ersten Homing wird gereinigt)
            gcmd.respond_info("Abstand Probe/Kontakt: zu wenige Messpunkte"
                              " oder Temperaturspanne < %.0f K - keine"
                              " Filament-Erkennung" % (self.GAP_MIN_SPAN,))
            self.probe_contact_gap = max(0., round(gap - .25, 2))
            self._set(self.name, 'probe_contact_gap',
                      "%.2f" % (self.probe_contact_gap,))
        self._wz_paper(gcmd, first=True)
    # 7. Papiertest
    def _wz_paper(self, gcmd, first=False):
        if first:
            # Düse (nicht die Probe - deren Gehäuse sitzt tiefer) auf Z10
            # über den Messpunkt, dann auf Z1 über dem gemessenen Bett
            self._lift_to(10.)
            self.toolhead.manual_move([self.bed_xy[0], self.bed_xy[1],
                                       None], self.travel_speed)
            self._run("G90")
            self._run("G0 Z1 F600")
        adjust = gcmd.get_float('ADJUST', 0.)
        if adjust:
            self._run("SET_GCODE_OFFSET Z_ADJUST=%.3f MOVE=1" % (adjust,))
        gm = self.printer.lookup_object('gcode_move').get_status(
            self.reactor.monotonic())
        height = gm['homing_origin'].z + gm['gcode_position'].z \
            - (self.last_offset or 0.)
        btn = []
        for a in (-.5, -.1, -.05, -.01, .01, .05, .1):
            btn.append(("%+.2f" % (a,), "CALIBRATE_SV08 STEP=PAPER ADJUST=%.2f"
                        % (a,), "secondary"))
        btn.append(("Kratzt leicht - speichern", "CALIBRATE_SV08"
                    " STEP=PAPER_SAVE", "primary"))
        btn.append(("Überspringen (Korrektur behalten)", "CALIBRATE_SV08"
                    " STEP=PAPER_SKIP", "secondary"))
        self._prompt("7. Papiertest", [
            "Papier unter die Düse legen (Vorsicht, heiß).",
            "Mit den Knöpfen absenken, bis das Papier beim Hin- und"
            " Herziehen leicht kratzt. Lieber in kleinen Schritten.",
            "Düse aktuell %.3f mm über der Messung." % (height,)],
            btn, [("Abbrechen", "CALIBRATE_SV08 STEP=CANCEL", "error")])
    def _wz_paper_save(self, gcmd):
        if self.last_offset is None:
            raise gcmd.error("Erst den Z-Nullpunkt messen (STEP=ZOFFSET)")
        gm = self.printer.lookup_object('gcode_move').get_status(
            self.reactor.monotonic())
        # Bett in Maschinen-Z = Babystep-Offset + G-Code-Höhe der Düse
        bed = gm['homing_origin'].z + gm['gcode_position'].z
        endstop = self._settings()['stepper_z']['position_endstop']
        corr = self.z_correction - (bed - self.last_offset)
        new_endstop = endstop - bed
        self.z_correction = corr
        self._set(self.name, 'z_correction', "%.4f" % (corr,))
        self._set('stepper_z', 'position_endstop', "%.4f" % (new_endstop,))
        self.wizard['paper'] = (bed, corr, new_endstop)
        self._paper_done("Korrektur Zelle/PEI: %.3f mm, Z-Nullpunkt"
                         " (position_endstop): %.3f mm." % (corr, new_endstop))
    def _wz_paper_skip(self, gcmd):
        self._paper_done("Papiertest übersprungen, Korrektur Zelle/PEI bleibt"
                         " %.3f mm." % (self.z_correction,))
    def _paper_done(self, result):
        self._run("G91")
        self._run("G0 Z10 F600")
        self._run("G90")
        self._run("M104 S0")
        self._run("M140 S0")
        self._prompt("7. Papiertest", [
            result,
            "Weiter: Input Shaper messen (ADXL im Druckkopf, ca. 3 Minuten,"
            " laut) - oder überspringen."],
            [("Input Shaper messen", "CALIBRATE_SV08 STEP=SHAPER",
              "primary"),
             ("Überspringen", "CALIBRATE_SV08 STEP=FINISH", "secondary")],
            [("Abbrechen", "CALIBRATE_SV08 STEP=CANCEL", "error")])
    # 8. Input Shaper
    def _wz_shaper(self, gcmd):
        self._prompt_end()
        self._ensure_leveled()
        self._run("SHAPER_CALIBRATE")
        self.wizard['shaper'] = True
        self._wz_finish(gcmd)
    def _wz_finish(self, gcmd):
        self._restore_idle_timeout()
        lines = ["Übernommen (wird mit SAVE_CONFIG gespeichert):"]
        lines += self.wizard.get('saved', [])
        if self.wizard.get('shaper'):
            lines.append("Input Shaper (Werte siehe Konsole)")
        lines.append("SAVE_CONFIG startet Klipper neu.")
        self._prompt("SV08 Kalibrierung fertig", lines,
                     [("Speichern + Neustart", "SAVE_CONFIG", "primary")],
                     [("Schließen ohne Speichern",
                       "CALIBRATE_SV08 STEP=CANCEL", "secondary")])

def load_config(config):
    return SV08Loadcell(config)
