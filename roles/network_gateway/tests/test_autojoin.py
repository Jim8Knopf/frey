#!/usr/bin/env python3
"""Exercise autojoin decisions with a fake NetworkManager, without radios."""
import os
import re
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]


class AutojoinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        defaults = yaml.safe_load((ROOT / 'defaults/main.yml').read_text())['network_gateway']
        options = defaults['upstream']['autojoin_open']
        options.update(state_dir=str(self.root / 'state'), scan_settle_seconds=0,
                       ssid_denylist=['Blocked'], unusable_grace_seconds=1)
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters['quote'] = shlex.quote
        template = env.from_string((ROOT / 'templates/frey-uplink-autojoin.sh.j2').read_text())
        self.script = self.root / 'autojoin'
        self.script.write_text(template.render(network_gateway=defaults))
        self.stub('ip', '#!/bin/sh\nexit 0\n')
        self.stub('logger', '#!/bin/sh\nexit 0\n')
        self.stub('nmcli', '''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as f: f.write(' '.join(args) + '\\n')
if args[:4] == ['-g', 'GENERAL.STATE', 'device', 'show']: print(os.environ.get('STATE', '30 (disconnected)'))
elif args[:4] == ['-g', 'GENERAL.CONNECTION', 'device', 'show']: print(os.environ.get('PROFILE', 'frey-open-current'))
elif args[:3] == ['networking', 'connectivity', 'check']: print(os.environ.get('CONNECTIVITY', 'full'))
elif args[:4] == ['-g', 'SIGNAL,SECURITY,SSID', 'device', 'wifi']: print(os.environ.get('SCAN', ''))
elif args[:4] == ['-g', 'NAME', 'connection', 'show']: print(os.environ.get('PROFILES', ''))
elif args[:4] == ['-g', 'connection.autoconnect', 'connection', 'show']: print(os.environ.get('AUTO', 'yes'))
elif args[:4] == ['-g', 'connection.uuid', 'connection', 'show']: print(os.environ.get('UUID', '11111111-1111-1111-1111-111111111111'))
elif args[:4] == ['-g', '802-11-wireless.ssid', 'connection', 'show']:
    # Per-profile SSIDs via SSIDMAP="profile=ssid;profile=ssid", so a test can
    # describe several profiles at once; SSID stays the single-value default.
    mapping = dict(e.split('=', 1) for e in os.environ.get('SSIDMAP', '').split(';') if '=' in e)
    print(mapping.get(args[4], os.environ.get('SSID', 'Current')))
elif args[:4] == ['-g', 'NAME,TIMESTAMP', 'connection', 'show']: pass
elif args[:2] == ['connection', 'modify'] and os.environ.get('FAIL_MODIFY'): sys.exit(1)
elif args[:2] == ['connection', 'up'] and os.environ.get('FAIL_UP'): sys.exit(1)
''')
        self.env = dict(os.environ, PATH=str(self.bin) + ':' + os.environ['PATH'], CALLS=str(self.root / 'calls'))

    def stub(self, name, data):
        path = self.bin / name
        path.write_text(data)
        path.chmod(0o755)

    def run_script(self, **kwargs):
        self.last = subprocess.run(['bash', str(self.script)], env={**self.env, **kwargs},
                                   check=True, capture_output=True, text=True)
        return (self.root / 'calls').read_text()

    def test_selection_skips_denied_secure_and_weak(self):
        calls = self.run_script(SCAN='95:--:Blocked\n90:WPA2:Secure\n20:--:Weak\n70:--:Good WiFi')
        self.assertIn('ssid Good WiFi autoconnect no', calls)
        self.assertNotIn('ssid Blocked', calls)
        self.assertNotIn('ssid Secure', calls)

    def test_slug_collision_has_distinct_keys(self):
        a = self.run_script(SCAN='70:--:A B')
        (self.root / 'calls').unlink()
        b = self.run_script(SCAN='70:--:A-B')
        self.assertNotEqual(next(x for x in a.splitlines() if x.startswith('connection add')), next(x for x in b.splitlines() if x.startswith('connection add')))

    def test_remembered_profiles_are_not_auto_connected(self):
        calls = self.run_script(STATE='100 (connected)', PROFILE='known', PROFILES='frey-open-old\nfrey-uplink-known')
        self.assertIn('connection modify frey-open-old connection.autoconnect no', calls)
        self.assertNotIn('connection modify frey-uplink-known', calls)

    def test_portal_is_not_disconnected(self):
        calls = self.run_script(STATE='100 (connected)', CONNECTIVITY='portal')
        self.assertNotIn('connection down', calls)
        self.assertFalse((self.root / 'state/unusable').exists())

    def test_disabled_connectivity_recovery_keeps_slow_saved_network(self):
        self.script.write_text(self.script.read_text().replace('UNUSABLE_GRACE="1"', 'UNUSABLE_GRACE="0"'))
        state = self.root / 'state'
        state.mkdir()
        (state / 'unusable').write_text('old 1\n')
        calls = self.run_script(STATE='100 (connected)', CONNECTIVITY='limited', PROFILE='frey-uplink-known')
        self.assertNotIn('networking connectivity check', calls)
        self.assertNotIn('connection down', calls)
        self.assertFalse((state / 'unusable').exists())

    def test_weak_open_network_can_be_selected(self):
        self.script.write_text(self.script.read_text().replace('MIN_SIGNAL="35"', 'MIN_SIGNAL="0"'))
        calls = self.run_script(SCAN='10:--:Weak')
        self.assertIn('ssid Weak autoconnect no', calls)

    def test_failed_open_connection_recovers_after_grace(self):
        self.run_script(STATE='100 (connected)', CONNECTIVITY='limited')
        health = self.root / 'state/unusable'
        key = health.read_text().split()[0]
        health.write_text(key + ' 1\n')
        calls = self.run_script(STATE='100 (connected)', CONNECTIVITY='limited')
        self.assertIn('connection down frey-open-current', calls)
        self.assertTrue((self.root / 'state/failed' / key).exists())

    def test_saved_connection_recovers_and_is_restored_after_backoff(self):
        self.run_script(STATE='100 (connected)', CONNECTIVITY='none', PROFILE='frey-uplink-known')
        health = self.root / 'state/unusable'
        health.write_text(health.read_text().split()[0] + ' 1\n')
        calls = self.run_script(STATE='100 (connected)', CONNECTIVITY='none', PROFILE='frey-uplink-known')
        uuid = '11111111-1111-1111-1111-111111111111'
        self.assertIn(f'connection modify uuid {uuid} connection.autoconnect no', calls)
        self.assertIn('connection down frey-uplink-known', calls)
        pause = self.root / 'state/paused' / uuid
        self.assertTrue(pause.exists())
        pause.write_text('1\n')
        (self.root / 'calls').unlink()
        calls = self.run_script(AUTO='no')
        self.assertIn(f'connection modify uuid {uuid} connection.autoconnect yes', calls)
        self.assertFalse(pause.exists())

    def test_saved_portal_is_left_connected(self):
        calls = self.run_script(STATE='100 (connected)', CONNECTIVITY='portal', PROFILE='frey-uplink-known')
        self.assertNotIn('connection down', calls)
        self.assertFalse((self.root / 'state/unusable').exists())

    def test_saved_profile_not_paused_without_valid_uuid(self):
        self.run_script(STATE='100 (connected)', CONNECTIVITY='none', PROFILE='frey-uplink-known', UUID='')
        health = self.root / 'state/unusable'
        health.write_text(health.read_text().split()[0] + ' 1\n')
        calls = self.run_script(STATE='100 (connected)', CONNECTIVITY='none', PROFILE='frey-uplink-known', UUID='')
        self.assertNotIn('connection down', calls)

    def test_restore_when_feature_disabled(self):
        self.run_script()
        uuid = '11111111-1111-1111-1111-111111111111'
        pause = self.root / 'state/paused' / uuid
        pause.write_text('9999999999\n')
        subprocess.run(['bash', str(self.script), '--restore'], env={**self.env, 'AUTO': 'no'}, check=True, capture_output=True, text=True)
        self.assertIn(f'connection modify uuid {uuid} connection.autoconnect yes', (self.root / 'calls').read_text())
        self.assertFalse(pause.exists())

    def test_restore_failure_preserves_pause_and_reports_failure(self):
        self.run_script()
        uuid = '11111111-1111-1111-1111-111111111111'
        pause = self.root / 'state/paused' / uuid
        pause.write_text('9999999999\n')
        result = subprocess.run(['bash', str(self.script), '--restore'], env={**self.env, 'AUTO': 'no', 'FAIL_MODIFY': '1'}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(pause.exists())

    def test_backoff_skips_network(self):
        self.run_script(STATE='100 (connected)', CONNECTIVITY='limited')
        health = self.root / 'state/unusable'
        health.write_text(health.read_text().split()[0] + ' 1\n')
        self.run_script(STATE='100 (connected)', CONNECTIVITY='limited')
        (self.root / 'calls').unlink()
        calls = self.run_script(SCAN='80:--:Current\n70:--:Other')
        self.assertIn('ssid Other autoconnect no', calls)
        self.assertNotIn('ssid Current autoconnect no', calls)

    # -----------------------------------------------------------------
    # Appliance SSIDs. A television or an air conditioner broadcasting its
    # own onboarding AP is open and often the STRONGEST signal in range, so
    # without a pattern filter it wins the selector outright and the radio
    # is spent associating with it. Every SSID below was really selected.
    # -----------------------------------------------------------------
    APPLIANCES = '90:--:midea_b1_0045\n88:--:DIRECT-xy-BRAVIA\n86:--:Living Room TV.v,\n84:--:CHORUSCONFIG\n40:--:Cafe WiFi'

    def test_appliance_ssids_are_pattern_denied(self):
        calls = self.run_script(SCAN=self.APPLIANCES)
        self.assertIn('ssid Cafe WiFi autoconnect no', calls)
        for ssid in ('midea_b1_0045', 'DIRECT-xy-BRAVIA', 'Living Room TV.v,', 'CHORUSCONFIG'):
            self.assertNotIn(f'ssid {ssid}', calls)

    def test_without_patterns_the_appliance_wins(self):
        """Mutation check: with the patterns gone the strongest appliance is
        selected, which is what the live van actually did."""
        self.script.write_text(self.script.read_text().replace(
            "'midea_*'", "'frey-no-such-pattern'"))
        calls = self.run_script(SCAN=self.APPLIANCES)
        self.assertIn('ssid midea_b1_0045 autoconnect no', calls)
        self.assertNotIn('ssid Cafe WiFi', calls)

    def test_patterns_match_case_insensitively_and_whole_ssid_only(self):
        calls = self.run_script(SCAN='90:--:MIDEA_UPPER\n80:--:Midea Cafe Lounge')
        self.assertNotIn('ssid MIDEA_UPPER', calls)
        # A pattern must describe the WHOLE name: a cafe that merely contains
        # a denied word is a real network and must stay selectable.
        self.assertIn('ssid Midea Cafe Lounge autoconnect no', calls)

    def test_pattern_denial_does_not_leak_nocasematch(self):
        """nocasematch must not escape is_pattern_denied: the profile-prefix
        tests that decide which connections are ours use the same operator."""
        calls = self.run_script(STATE='100 (connected)', PROFILE='known',
                                PROFILES='FREY-OPEN-shouty\nfrey-open-old')
        self.assertIn('connection modify frey-open-old connection.autoconnect no', calls)
        self.assertNotIn('connection modify FREY-OPEN-shouty', calls)

    # -----------------------------------------------------------------
    # Backoff. A flat window equal to the timer interval expires exactly as
    # the next run begins and so suppresses nothing: that is how one dead
    # vehicle AP absorbed 230 attempts over 15h15m.
    # -----------------------------------------------------------------
    def test_failed_join_is_not_retried_on_the_next_run(self):
        calls = self.run_script(SCAN='70:--:Dead AP', FAIL_UP='1')
        self.assertIn('ssid Dead AP', calls)
        (self.root / 'calls').unlink()
        calls = self.run_script(SCAN='70:--:Dead AP', FAIL_UP='1')
        self.assertNotIn('ssid Dead AP', calls)
        self.assertNotIn('connection up', calls)

    def test_backoff_window_doubles_per_consecutive_failure(self):
        windows = []
        for _ in range(4):
            self.run_script(SCAN='70:--:Dead AP', FAIL_UP='1')
            windows.append(int(re.search(r'backing off for (\d+)s', self.last.stdout).group(1)))
            # Expire the marker so the next run re-attempts it, which is what
            # a real van does by parking next to the same dead AP for hours.
            marker = next((self.root / 'state/failed').iterdir())
            os.utime(marker, (0, 0))
        base = windows[0]
        self.assertEqual(windows, [base, base * 2, base * 4, base * 8])

    def test_backoff_window_is_capped(self):
        self.script.write_text(self.script.read_text().replace(
            'FAIL_TTL_MAX="21600"', 'FAIL_TTL_MAX="3600"'))
        windows = []
        for _ in range(4):
            self.run_script(SCAN='70:--:Dead AP', FAIL_UP='1')
            windows.append(int(re.search(r'backing off for (\d+)s', self.last.stdout).group(1)))
            os.utime(next((self.root / 'state/failed').iterdir()), (0, 0))
        self.assertEqual(windows, [1800, 3600, 3600, 3600])

    def test_successful_join_resets_the_failure_count(self):
        self.run_script(SCAN='70:--:Flaky', FAIL_UP='1')
        # Expire the marker, or the SSID is simply skipped and never retried.
        os.utime(next((self.root / 'state/failed').iterdir()), (0, 0))
        self.run_script(SCAN='70:--:Flaky')
        self.assertFalse(list((self.root / 'state/failed').iterdir()))
        # With the count cleared, the next failure starts from the base window
        # rather than resuming the doubling where it left off.
        self.run_script(SCAN='70:--:Flaky', FAIL_UP='1')
        self.assertIn('failure 1, backing off for 1800s', self.last.stdout)

    def test_empty_legacy_marker_counts_as_one_failure(self):
        """Markers predating the counter are empty files and must keep
        behaving as the old flat window did rather than reading as zero."""
        failed = self.root / 'state/failed'
        failed.mkdir(parents=True)
        key = subprocess.run(['bash', '-c', 'printf %s "Dead AP" | sha256sum | cut -c1-16'],
                             capture_output=True, text=True).stdout.strip()
        (failed / key).touch()
        calls = self.run_script(SCAN='70:--:Dead AP')
        self.assertNotIn('ssid Dead AP', calls)

    def test_defaults_keep_the_backoff_longer_than_the_interval(self):
        options = yaml.safe_load((ROOT / 'defaults/main.yml').read_text())
        options = options['network_gateway']['upstream']['autojoin_open']
        self.assertGreater(options['failure_backoff_seconds'], options['interval_seconds'])
        self.assertGreaterEqual(options['failure_backoff_max_seconds'],
                                options['failure_backoff_seconds'])


    # -----------------------------------------------------------------
    # Profiles the role did not create. `nmcli device wifi connect` makes a
    # profile with autoconnect already on and a name matching none of the
    # role's prefixes, which is the normal way to join somewhere new.
    # -----------------------------------------------------------------
    HANDMADE = dict(PROFILES='Cafe WiFi', SSIDMAP='Cafe WiFi=Cafe WiFi', AUTO='yes')

    def test_a_handmade_profile_owns_its_ssid(self):
        calls = self.run_script(SCAN='80:--:Cafe WiFi\n70:--:Other', **self.HANDMADE)
        self.assertIn('ssid Other autoconnect no', calls)
        # A second, opportunistic profile for a network that already has a
        # working one means two profiles NetworkManager can disagree about.
        self.assertNotIn('ssid Cafe WiFi', calls)

    def test_without_the_autoconnect_test_a_handmade_profile_is_duplicated(self):
        """Mutation check: matching on name prefix instead of on behaviour is
        exactly what made stock-nmcli profiles invisible here."""
        self.script.write_text(self.script.read_text().replace(
            '= yes ]', '= __never__ ]'))
        calls = self.run_script(SCAN='80:--:Cafe WiFi\n70:--:Other', **self.HANDMADE)
        self.assertIn('ssid Cafe WiFi autoconnect no', calls)

    def test_a_handmade_profile_is_not_stripped_of_autoconnect(self):
        """Only the selector's own profiles have autoconnect disabled; doing it
        to a hand-made one would silently stop it ever connecting again."""
        calls = self.run_script(STATE='100 (connected)', PROFILE='Cafe WiFi', **self.HANDMADE)
        self.assertNotIn('connection modify Cafe WiFi', calls)

    def test_a_dead_handmade_network_is_abandoned_and_paused(self):
        """It autoconnects, so disconnecting alone would have NetworkManager
        reconnect it at once - the squat this window exists to end."""
        self.run_script(STATE='100 (connected)', CONNECTIVITY='none',
                        PROFILE='Cafe WiFi', **self.HANDMADE)
        health = self.root / 'state/unusable'
        health.write_text(health.read_text().split()[0] + ' 1\n')
        calls = self.run_script(STATE='100 (connected)', CONNECTIVITY='none',
                                PROFILE='Cafe WiFi', **self.HANDMADE)
        uuid = '11111111-1111-1111-1111-111111111111'
        self.assertIn(f'connection modify uuid {uuid} connection.autoconnect no', calls)
        self.assertIn('connection down Cafe WiFi', calls)


if __name__ == '__main__':
    unittest.main()
