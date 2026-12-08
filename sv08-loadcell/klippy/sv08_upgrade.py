# UPGRADE_CONFIG: config upgrade after an update, from the Klipper console
#
# An update in Mainsail's update tab only fetches the new state (git pull)
# and restarts Klipper - enough for macros and Python code. If an update
# needs more (entries in moonraker.conf or printer.cfg, system files), it
# bumps sv08-loadcell/config-version. Klipper then reports at startup that
# UPGRADE_CONFIG is needed (Mainsail notification bell + red console line).
# The command runs install.sh --upgrade in the background (output in the
# console and in logs/sv08-upgrade.log), then restarts Moonraker (if
# changed) and Klipper.
#
# Section [sv08_upgrade] in sv08-loadcell.cfg. The symlink into
# klippy/extras is created by sv08_loadcell.py (also after an update).
#
# Copyright (C) 2026  Jane0899
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import hashlib, logging, os, re, subprocess

ANSI = re.compile(r'\x1b\[[0-9;]*m')

def read_int(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0

def file_hash(path):
    try:
        with open(path, 'rb') as f:
            return hashlib.sha1(f.read()).hexdigest()
    except OSError:
        return None

class SV08Upgrade:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.lc_dir = os.path.dirname(os.path.dirname(
            os.path.realpath(__file__)))
        cfg_file = self.printer.get_start_args()['config_file']
        self.cfg_dir = os.path.dirname(os.path.abspath(cfg_file))
        data_dir = os.path.dirname(self.cfg_dir)
        # install.sh schreibt hierhin die eingespielte config-version
        self.installed_file = os.path.join(data_dir, '.sv08-loadcell-version')
        self.log_file = os.path.join(data_dir, 'logs', 'sv08-upgrade.log')
        self.done_file = os.path.join(data_dir, 'logs', 'sv08-upgrade.done')
        self.proc = None
        self.log_pos = 0
        self.mr_hash = None
        self.gcode.register_command(
            'UPGRADE_CONFIG', self.cmd_UPGRADE_CONFIG,
            desc="sv08-loadcell: adapt the config after an update"
                 " (install.sh --upgrade), then restart")
        self.printer.register_event_handler("klippy:ready", self._ready)
    def required(self):
        return read_int(os.path.join(self.lc_dir, 'config-version'))
    def installed(self):
        return read_int(self.installed_file)
    def _upgrade_msg(self):
        return ("sv08-loadcell: config upgrade needed (config is at version"
                " %d, the update needs %d) - enter UPGRADE_CONFIG in the"
                " console" % (self.installed(), self.required()))
    def _ready(self):
        # A console line is easy to miss (Mainsail shows no popup on the
        # dashboard, and none at all if it was opened later). A runtime
        # warning lands in Mainsail's notification bell and stays there
        # until Klipper restarts after UPGRADE_CONFIG.
        if self.installed() < self.required():
            pconfig = self.printer.lookup_object('configfile')
            warn = getattr(pconfig, 'runtime_warning', None)
            if warn is not None:
                warn(self._upgrade_msg())
        # wait briefly so Mainsail has reconnected after the restart
        self.reactor.register_timer(self._report,
                                    self.reactor.monotonic() + 3.)
    def _report(self, eventtime):
        if os.path.exists(self.done_file):
            try:
                os.remove(self.done_file)
            except OSError:
                pass
            self.gcode.respond_info("UPGRADE_CONFIG: done, config is now at"
                                    " version %d" % (self.installed(),))
        if self.installed() < self.required():
            self.gcode.respond_raw("!! " + self._upgrade_msg())
        return self.reactor.NEVER
    def cmd_UPGRADE_CONFIG(self, gcmd):
        sr = self.printer.lookup_object('service_restart', None)
        if sr is None:
            raise gcmd.error("UPGRADE_CONFIG needs [service_restart]")
        if sr.printing():
            raise gcmd.error("UPGRADE_CONFIG: not while printing")
        if self.proc is not None:
            raise gcmd.error("UPGRADE_CONFIG is already running")
        self.mr_hash = file_hash(os.path.join(self.cfg_dir, 'moonraker.conf'))
        env = dict(os.environ, SV08_NO_RESTART='1')
        log = open(self.log_file, 'w')
        try:
            self.proc = subprocess.Popen(
                ['bash', os.path.join(self.lc_dir, 'install.sh'),
                 '--upgrade'], env=env, cwd=os.path.expanduser('~'),
                stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, start_new_session=True,
                close_fds=True)
        finally:
            log.close()
        self.log_pos = 0
        gcmd.respond_info("UPGRADE_CONFIG: install.sh --upgrade running"
                          " (log: logs/sv08-upgrade.log)")
        self.reactor.register_timer(self._poll, self.reactor.NOW)
    def _relay(self):
        # new lines from the log into the console
        try:
            with open(self.log_file, 'rb') as f:
                f.seek(self.log_pos)
                data = f.read()
        except OSError:
            return
        end = data.rfind(b'\n') + 1
        self.log_pos += end
        for line in data[:end].decode('utf-8', 'replace').splitlines():
            line = ANSI.sub('', line).rstrip()
            if line:
                self.gcode.respond_info(line)
    def _poll(self, eventtime):
        self._relay()
        rc = self.proc.poll()
        if rc is None:
            return eventtime + .5
        self.proc = None
        self._relay()
        if rc:
            self.gcode.respond_raw(
                "!! UPGRADE_CONFIG failed (code %d) - nothing restarted,"
                " details in logs/sv08-upgrade.log" % (rc,))
            return self.reactor.NEVER
        services = ['klipper']
        if file_hash(os.path.join(self.cfg_dir, 'moonraker.conf')) \
                != self.mr_hash:
            services.insert(0, 'moonraker')
        try:
            open(self.done_file, 'w').close()
        except OSError:
            logging.exception("sv08_upgrade: %s", self.done_file)
        self.gcode.respond_info("UPGRADE_CONFIG: restarting %s"
                                % (" and ".join(services),))
        self.printer.lookup_object('service_restart').restart(*services)
        return self.reactor.NEVER

def load_config(config):
    return SV08Upgrade(config)
