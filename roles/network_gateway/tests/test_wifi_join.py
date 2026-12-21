#!/usr/bin/env python3
"""Exercise `frey-wifi` against a fake NetworkManager, without radios."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]

# A fake nmcli. Profile state is kept in files under $NMDIR so a join in one
# invocation is visible to the `list`/`export` invocation that follows, which
# is what the multi-step flows below actually depend on.
FAKE_NMCLI = r'''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
d = os.environ['NMDIR']
with open(os.environ['CALLS'], 'a') as f:
    f.write(' '.join(args) + '\n')


def names():
    return sorted(n for n in os.listdir(d))


def prop(name, key, default=''):
    p = os.path.join(d, name, key)
    return open(p).read().strip() if os.path.exists(p) else default


def setprop(name, key, value):
    os.makedirs(os.path.join(d, name), exist_ok=True)
    with open(os.path.join(d, name, key), 'w') as f:
        f.write(value)


if args[:1] == ['-g'] and 'NAME' in args[1] and args[2:4] == ['connection', 'show']:
    print('\n'.join(names()))
elif args[:2] == ['connection', 'show'] or (args[0] in ('-g', '-s') and 'connection' in args):
    # -g <prop> connection show <name>   /   -s -g <prop> connection show <name>
    g = args.index('-g')
    key = args[g + 1]
    name = args[-1]
    if name not in names():
        sys.exit(10)
    print(prop(name, key))
elif args[:2] == ['connection', 'add']:
    name = args[args.index('con-name') + 1]
    setprop(name, 'connection.autoconnect', 'yes')
    setprop(name, '802-11-wireless.ssid', args[args.index('ssid') + 1])
elif args[:2] == ['connection', 'modify']:
    name = args[2]
    if name not in names():
        sys.exit(10)
    rest = args[3:]
    for i in range(0, len(rest) - 1, 2):
        setprop(name, rest[i], rest[i + 1])
elif args[:2] == ['connection', 'delete']:
    name = args[2]
    if name not in names():
        sys.exit(10)
    import shutil
    shutil.rmtree(os.path.join(d, name))
elif args[:2] == ['connection', 'up']:
    if os.environ.get('FAIL_UP'):
        sys.exit(1)
elif args[:4] == ['-g', 'GENERAL.CONNECTION', 'device', 'show']:
    print(os.environ.get('ACTIVE', ''))
elif args[:3] == ['networking', 'connectivity', 'check']:
    print(os.environ.get('CONNECTIVITY', 'full'))
'''


class WifiJoinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.nmdir = self.root / 'nm'
        self.nmdir.mkdir()
        self.state = self.root / 'state'
        (self.state / 'failed').mkdir(parents=True)

        defaults = yaml.safe_load((ROOT / 'defaults/main.yml').read_text())['network_gateway']
        defaults['downstream'].setdefault('ap', {})['ssid'] = 'FreyHub'
        defaults['upstream']['autojoin_open']['state_dir'] = str(self.state)
        env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True)
        env.filters['quote'] = shlex.quote
        template = env.from_string((ROOT / 'templates/frey-wifi.sh.j2').read_text())
        self.script = self.root / 'frey-wifi'
        self.script.write_text(template.render(network_gateway=defaults))

        self.stub('id', '#!/bin/sh\necho 0\n')
        self.stub('ip', '''#!/bin/sh
case "$*" in
  *"-4 -brief addr show"*) echo "wlan1 UP 192.0.2.10/24" ;;
  *) exit 0 ;;
esac
''')
        self.stub('nmcli', FAKE_NMCLI)
        self.env = dict(os.environ,
                        PATH=str(self.bin) + ':' + os.environ['PATH'],
                        CALLS=str(self.root / 'calls'),
                        NMDIR=str(self.nmdir))

    def stub(self, name, data):
        path = self.bin / name
        path.write_text(data)
        path.chmod(0o755)

    def profile(self, name, **props):
        (self.nmdir / name).mkdir(parents=True, exist_ok=True)
        for key, value in props.items():
            (self.nmdir / name / key.replace('_', '-').replace('--', '.')).write_text(value)

    def set_prop(self, name, key, value):
        (self.nmdir / name).mkdir(parents=True, exist_ok=True)
        (self.nmdir / name / key).write_text(value)

    def invoke(self, *args, stdin='', expect=0, **kwargs):
        r = subprocess.run(['bash', str(self.script), *args],
                           env={**self.env, **kwargs}, input=stdin,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, expect,
                         f'rc={r.returncode}\nstdout={r.stdout}\nstderr={r.stderr}')
        self.last = r
        return r.stdout + r.stderr

    def names(self):
        return sorted(p.name for p in self.nmdir.iterdir())

    def key(self, ssid):
        return subprocess.run(['bash', '-c', f'printf %s {shlex.quote(ssid)} | sha256sum | cut -c1-16'],
                              capture_output=True, text=True).stdout.strip()

    # -----------------------------------------------------------------
    # join
    # -----------------------------------------------------------------
    def test_join_saves_an_autoconnecting_profile(self):
        self.invoke('join', 'Campground WiFi', stdin='hunter2\n')
        name = next(n for n in self.names() if n.startswith('frey-saved-'))
        self.assertEqual((self.nmdir / name / 'connection.autoconnect').read_text(), 'yes')
        self.assertEqual((self.nmdir / name / 'connection.autoconnect-priority').read_text(), '20')
        self.assertEqual((self.nmdir / name / '802-11-wireless.ssid').read_text(), 'Campground WiFi')
        self.assertEqual((self.nmdir / name / '802-11-wireless-security.psk').read_text(), 'hunter2')
        self.assertEqual((self.nmdir / name / '802-11-wireless-security.key-mgmt').read_text(), 'wpa-psk')

    def test_join_uses_the_saved_prefix_not_the_pruned_one(self):
        """A frey-uplink-* profile is deleted by the role's prune step and a
        frey-open-* one has its autoconnect disabled every autojoin run, so
        either prefix loses the network silently."""
        self.invoke('join', 'Campground WiFi', '--open')
        name = next(n for n in self.names())
        self.assertTrue(name.startswith('frey-saved-'))
        self.assertFalse(name.startswith('frey-uplink-'))
        self.assertFalse(name.startswith('frey-open-'))

    def test_join_open_network_sets_no_security(self):
        self.invoke('join', 'Free WiFi', '--open')
        name = next(n for n in self.names())
        self.assertEqual((self.nmdir / name / '802-11-wireless-security.key-mgmt').read_text(), '')
        self.assertNotIn('--open', (self.root / 'calls').read_text())

    def test_join_honours_an_explicit_priority(self):
        self.invoke('join', 'Campground WiFi', '--open', '--priority', '45')
        name = next(n for n in self.names())
        self.assertEqual((self.nmdir / name / 'connection.autoconnect-priority').read_text(), '45')

    def test_join_rejects_a_non_numeric_priority(self):
        out = self.invoke('join', 'X', '--open', '--priority', 'soon', expect=1)
        self.assertIn('needs a number', out)
        self.assertEqual(self.names(), [])

    def test_join_refuses_the_freyhub_ssid(self):
        out = self.invoke('join', 'FreyHub', '--open', expect=1)
        self.assertIn('FreyHub', out)
        self.assertEqual(self.names(), [])

    def test_without_the_hub_guard_freyhub_would_be_reconfigured(self):
        """Mutation check: the AP SSID is refused by that test and nothing
        else, so removing it really does let the uplink steal FreyHub."""
        self.script.write_text(self.script.read_text().replace(
            '[ "${ssid}" != "${HUB_SSID}" ] ||', '[ "${ssid}" != "__never__" ] ||'))
        self.invoke('join', 'FreyHub', '--open')
        self.assertTrue(any(n.startswith('frey-saved-') for n in self.names()))

    def test_join_refuses_a_network_the_vault_declares(self):
        self.profile('frey-uplink-GOS-JK')
        self.set_prop('frey-uplink-GOS-JK', '802-11-wireless.ssid', 'GOS JK')
        out = self.invoke('join', 'GOS JK', '--open', expect=1)
        self.assertIn('already a declared network', out)
        self.assertIn('ansible-vault edit', out)
        self.assertFalse(any(n.startswith('frey-saved-') for n in self.names()))

    def test_join_replaces_the_opportunistic_duplicate(self):
        """Two profiles for one network means autojoin disabling autoconnect
        on one of them every run, and the prune step owning neither."""
        self.invoke('join', 'Cafe', '--open')
        saved = next(n for n in self.names())
        open_name = saved.replace('frey-saved-', 'frey-open-', 1)
        self.profile(open_name)
        self.set_prop(open_name, '802-11-wireless.ssid', 'Cafe')
        self.invoke('join', 'Cafe', '--open')
        self.assertNotIn(open_name, self.names())
        self.assertIn(saved, self.names())

    def test_join_clears_the_selector_backoff(self):
        """Without this the network is skipped for hours despite having just
        been joined on purpose."""
        marker = self.state / 'failed' / self.key('Cafe')
        marker.write_text('4\n')
        self.invoke('join', 'Cafe', '--open')
        self.assertFalse(marker.exists())

    def test_join_reports_a_captive_portal_rather_than_claiming_success(self):
        out = self.invoke('join', 'Hotel', '--open', CONNECTIVITY='portal')
        self.assertIn('sign-in page', out)

    def test_join_keeps_the_profile_when_it_does_not_come_up(self):
        """A wrong password or an AP out of range must still leave something
        for NetworkManager to retry, not vanish."""
        out = self.invoke('join', 'Campground WiFi', stdin='wrong\n', expect=1, FAIL_UP='1')
        self.assertIn('did not come up', out)
        self.assertTrue(any(n.startswith('frey-saved-') for n in self.names()))

    def test_join_needs_root(self):
        self.stub('id', '#!/bin/sh\necho 1000\n')
        out = self.invoke('join', 'Cafe', '--open', expect=1)
        self.assertIn('needs root', out)

    # -----------------------------------------------------------------
    # list / forget / export
    # -----------------------------------------------------------------
    def test_list_classifies_each_prefix_and_marks_the_active_one(self):
        for name, ssid in (('frey-uplink-GOS-JK', 'GOS JK'),
                           ('frey-saved-Cafe-1111111111111111', 'Cafe'),
                           ('frey-open-Maccas-2222222222222222', 'Maccas'),
                           ('frey-hub-ap', 'FreyHub')):
            self.profile(name)
            self.set_prop(name, '802-11-wireless.ssid', ssid)
        out = self.invoke('list', ACTIVE='frey-saved-Cafe-1111111111111111')
        self.assertRegex(out, r'GOS JK\s+declared')
        self.assertRegex(out, r'Cafe\s+saved.*connected')
        self.assertRegex(out, r'Maccas\s+open')
        # FreyHub is not an uplink profile and must not be offered as one.
        self.assertNotIn('FreyHub', out)

    def test_forget_removes_only_the_saved_profile(self):
        self.invoke('join', 'Cafe', '--open')
        self.profile('frey-uplink-GOS-JK')
        self.set_prop('frey-uplink-GOS-JK', '802-11-wireless.ssid', 'GOS JK')
        self.invoke('forget', 'Cafe')
        self.assertEqual(self.names(), ['frey-uplink-GOS-JK'])

    def test_forget_refuses_a_declared_network(self):
        self.profile('frey-uplink-GOS-JK')
        self.set_prop('frey-uplink-GOS-JK', '802-11-wireless.ssid', 'GOS JK')
        out = self.invoke('forget', 'GOS JK', expect=1)
        self.assertIn('no saved network', out)
        self.assertEqual(self.names(), ['frey-uplink-GOS-JK'])

    def test_export_withholds_passwords_unless_asked(self):
        self.invoke('join', 'Campground WiFi', stdin='hunter2\n')
        out = self.invoke('export')
        self.assertNotIn('hunter2', out)
        self.assertIn('Passwords withheld', out)
        out = self.invoke('export', '--with-secrets')
        self.assertIn('hunter2', out)

    def test_export_emits_parseable_yaml(self):
        self.invoke('join', 'Cafe: the "good" one', stdin='pw\n')
        out = self.invoke('export', '--with-secrets')
        body = '\n'.join(l for l in out.splitlines() if not l.strip().startswith('#'))
        parsed = yaml.safe_load('networks:\n' + body)
        self.assertEqual(parsed['networks'], [
            {'ssid': 'Cafe: the "good" one', 'password': 'pw', 'priority': 20}])

    def test_export_says_so_when_there_is_nothing_to_export(self):
        out = self.invoke('export')
        self.assertIn('no saved networks yet', out)


if __name__ == '__main__':
    unittest.main()
