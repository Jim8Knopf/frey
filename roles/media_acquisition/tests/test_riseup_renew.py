import contextlib
import fcntl
import io
import ipaddress
import pathlib
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from jinja2 import Template


def load(stub_health=True):
    """The rendered helper as an importable module.

    health() shells out to `docker inspect gluetun`, so by default it is
    replaced with the answer a machine holding no tunnel gives. Without that,
    every test that reaches main() would behave differently when run on the Pi
    -- where the container does exist and may well be unhealthy -- than in CI.
    Pass stub_health=False to exercise the real one.
    """
    source = pathlib.Path(__file__).parents[1] / 'templates' / 'frey-riseup-renew.py.j2'
    services = {name: {'enabled': True} for name in ['qbittorrent', 'prowlarr', 'slskd', 'jackett', 'byparr']}
    rendered = Template(source.read_text()).render(media={'appdata_dir': '/tmp/frey-test'}, media_acquisition={'stack_dir': '/tmp/test-stack', 'services': services}, frey={'base_dir': '/tmp/frey-test'})
    module = types.ModuleType('riseup_renew')
    exec(compile(rendered, str(source), 'exec'), module.__dict__)
    # Nothing in these tests may read or write the real host's rotation state,
    # and METRIC_DIR must not exist so emit_metrics() stays a no-op unless a
    # test opts in.
    module.ENDPOINT_STATE = '/tmp/frey-test-nonexistent/endpoints.json'
    module.ROTATE_STAMP = '/tmp/frey-test-nonexistent/last-rotate'
    module.METRIC_DIR = '/tmp/frey-test-nonexistent/textfile'
    module.METRIC_FILE = module.METRIC_DIR + '/media_vpn_endpoint.prom'
    if stub_health:
        module.health = lambda: (None, 0)
    return module


class CertificateChecks(unittest.TestCase):
    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.module.PROFILE = str(pathlib.Path(self.temp.name) / 'profile')
        # PENDING is derived from PROFILE at import, so it must be redirected too.
        self.module.PENDING = self.module.PROFILE + '.restart-pending'

    def test_expiry_checks_client_certificate_not_server_ca(self):
        pathlib.Path(self.module.PROFILE).write_text(
            '<ca>\n-----BEGIN CERTIFICATE-----\nSERVER_CA\n-----END CERTIFICATE-----\n</ca>\n'
            '<cert>\n-----BEGIN CERTIFICATE-----\nCLIENT_CERT\n-----END CERTIFICATE-----\n</cert>\n')
        with patch.object(self.module.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0)) as run:
            self.assertTrue(self.module.still_valid())
            self.assertIn('CLIENT_CERT', run.call_args.kwargs['input'])
            self.assertNotIn('SERVER_CA', run.call_args.kwargs['input'])

    def test_missing_client_certificate_requires_renewal(self):
        pathlib.Path(self.module.PROFILE).write_text('<ca>only</ca>')
        self.assertFalse(self.module.still_valid())

    def test_invalid_certificate_requires_renewal(self):
        pathlib.Path(self.module.PROFILE).write_text('<cert>-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----</cert>')
        with patch.object(self.module.subprocess, 'run', return_value=types.SimpleNamespace(returncode=1)):
            self.assertFalse(self.module.still_valid())

    def test_restart_recreates_all_clients_after_vpn_is_healthy(self):
        pathlib.Path(self.module.PENDING).write_text('')
        with patch.object(self.module.subprocess, 'run') as run, \
             patch.object(self.module.subprocess, 'check_output', return_value='healthy'):
            self.module.restart_vpn_and_clients()
        self.assertEqual(run.call_args_list[0].args[0], ['docker', 'restart', 'gluetun'])
        self.assertIn('--force-recreate', run.call_args_list[1].args[0])
        self.assertEqual(run.call_args_list[1].args[0][-5:], self.module.CLIENTS)
        # The marker is cleared once the rebuild has actually succeeded.
        self.assertFalse(pathlib.Path(self.module.PENDING).exists())

    def test_clearing_an_already_gone_marker_is_not_an_error(self):
        # Dying here would undo a rebuild that already worked.
        with patch.object(self.module.subprocess, 'run'), \
             patch.object(self.module.subprocess, 'check_output', return_value='healthy'):
            self.module.restart_vpn_and_clients()

    def test_clients_are_recreated_even_when_the_tunnel_never_goes_healthy(self):
        """The 2026-12-02 fault, and the reason the order matters.

        The dispatcher hook fired on a bad uplink, Gluetun restarted into a
        NEW network namespace, the tunnel did not come up inside the 180s
        wait, and the RuntimeError aborted the function before the recreate --
        so qBittorrent, Prowlarr, Jackett and Byparr stayed attached to the
        namespace Gluetun had abandoned, with no route out, for two days,
        every one of them reporting Up (healthy).

        Clients in a namespace whose tunnel is down recover by themselves.
        Clients in an abandoned namespace never do, so the recreate must not
        be conditional on the health verdict.
        """
        pathlib.Path(self.module.PENDING).write_text('')
        with patch.object(self.module.subprocess, 'run') as run, \
             patch.object(self.module.subprocess, 'check_output', return_value='unhealthy'), \
             patch.object(self.module.time, 'sleep'), \
             self.assertRaises(RuntimeError):
            self.module.restart_vpn_and_clients()
        recreated = [c for c in run.call_args_list if '--force-recreate' in c.args[0]]
        self.assertEqual(len(recreated), 1)
        self.assertEqual(recreated[0].args[0][-5:], self.module.CLIENTS)
        # The health verdict still surfaces -- but after the clients have been
        # moved, never instead of moving them.
        self.assertFalse(pathlib.Path(self.module.PENDING).exists())


class GatewaySelection(unittest.TestCase):
    """A gateway dies far more often than the certificate expires.

    Measured 2026-11-17, five of Riseup's sixteen gateways refused TCP/80 --
    including the one the helper used to hardcode, which the API still
    advertised. The tunnel stayed down and every client sharing its network
    namespace stayed in `Created`, so nothing downloaded at all.
    """

    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.module.PROFILE = str(pathlib.Path(self.temp.name) / 'profile')
        # PENDING is derived from PROFILE at import, so it must be redirected too.
        self.module.PENDING = self.module.PROFILE + '.restart-pending'

    def select(self, current, advertised, latencies):
        """Run main() with the probe results a parked van would see."""
        with patch.object(self.module, 'still_valid', return_value=True), \
             patch.object(self.module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(self.module, 'current_remotes', return_value=current), \
             patch.object(self.module, 'candidates', return_value=advertised), \
             patch.object(self.module, 'latency', side_effect=lambda address, port=None: latencies.get(address)), \
             patch.object(self.module, 'have_internet', return_value=True), \
             patch.object(self.module, 'restarted_recently', return_value=False), \
             patch.object(self.module, 'obtain') as obtain, \
             patch.object(self.module, 'write') as write, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        self.obtain = obtain
        self.write = write
        self.stdout = out.getvalue().strip()
        return write.call_args.args[0] if write.call_args else None

    def test_dead_gateway_is_replaced_even_while_the_certificate_is_valid(self):
        profile = self.select(['203.0.113.9'], ['198.51.100.1', '198.51.100.2'],
                              {'198.51.100.1': 0.4, '198.51.100.2': 0.1})
        self.assertEqual(self.stdout, 'updated')
        self.assertNotIn('203.0.113.9', profile)
        self.assertIn('remote 198.51.100.2 80', profile)
        # A valid certificate is reused rather than needlessly re-fetched.
        self.obtain.assert_not_called()

    def test_a_reachable_gateway_is_left_alone(self):
        profile = self.select(['203.0.113.9'], ['198.51.100.1'], {'203.0.113.9': 0.2})
        self.assertEqual(self.stdout, 'unchanged')
        self.assertIsNone(profile)
        self.write.assert_not_called()

    @staticmethod
    def remote_lines(profile):
        return [line for line in profile.splitlines() if line.startswith('remote ')]

    @classmethod
    def gateways(cls, profile):
        """The gateway addresses in profile order, once each."""
        addresses = [line.split()[1] for line in cls.remote_lines(profile)]
        return list(dict.fromkeys(addresses))

    def test_every_live_gateway_is_written_nearest_first(self):
        profile = self.select(['203.0.113.9'], ['198.51.100.1', '198.51.100.2', '198.51.100.3'],
                              {'198.51.100.1': 0.4, '198.51.100.2': 0.1, '198.51.100.3': 0.2})
        # Order matters because the FIRST remote is the only one that reaches
        # the tunnel: Gluetun parses this profile and renders a target.ovpn
        # holding one `remote` line. This test used to claim the extra remotes
        # let OpenVPN ride out a dead gateway unaided, and that is false --
        # verified on the Pi 2026-12-10, where a 24-remote profile produced
        # `remote 51.158.144.32 80` and 407 consecutive attempts to it. The
        # rest of the list is the menu rotate() walks.
        self.assertEqual(self.gateways(profile), ['198.51.100.2', '198.51.100.3', '198.51.100.1'])

    def test_dead_gateways_are_never_written(self):
        profile = self.select(['203.0.113.9'], ['198.51.100.1', '198.51.100.2'],
                              {'198.51.100.2': 0.1})
        self.assertEqual(self.gateways(profile), ['198.51.100.2'])

    def test_the_remote_list_is_capped(self):
        advertised = ['198.51.100.%d' % n for n in range(1, 16)]
        profile = self.select(['203.0.113.9'], advertised, {a: 0.1 for a in advertised})
        # The cap is on gateways; each one contributes a remote per port.
        self.assertEqual(len(self.gateways(profile)), self.module.REMOTES_MAX)
        self.assertEqual(len(self.remote_lines(profile)),
                         self.module.REMOTES_MAX * len(self.module.REMOTE_PORTS))

    def test_a_blocked_port_keeps_the_advertised_gateways(self):
        """Every probe failing means the venue blocks 80, not that Riseup is gone."""
        profile = self.select(['203.0.113.9'], ['198.51.100.1', '198.51.100.2'], {})
        self.assertEqual(self.gateways(profile), ['198.51.100.1', '198.51.100.2'])

    def test_each_gateway_is_offered_on_every_port(self):
        """A venue that mangles one port must not take the tunnel down.

        Measured 2026-11-29: a transparent HTTP proxy accepted TCP/80 to every
        gateway and then never completed OpenVPN's TLS negotiation, and a
        profile of port-80-only remotes had nothing else to try.
        """
        profile = self.select(['203.0.113.9'], ['198.51.100.1'], {'198.51.100.1': 0.1})
        self.assertEqual(self.remote_lines(profile),
                         ['remote 198.51.100.1 %d' % port for port in self.module.REMOTE_PORTS])
        # 80 first: it is the port that survives a captive portal.
        self.assertEqual(self.module.REMOTE_PORTS[0], 80)
        self.assertGreater(len(self.module.REMOTE_PORTS), 1)

    def test_ports_are_grouped_by_gateway_not_by_port(self):
        """Grouping by port would retry the broken transport on every gateway
        first, at a 60s TLS timeout apiece, before reaching a working one."""
        profile = self.select(['203.0.113.9'], ['198.51.100.1', '198.51.100.2'],
                              {'198.51.100.1': 0.1, '198.51.100.2': 0.2})
        addresses = [line.split()[1] for line in self.remote_lines(profile)]
        # Every remote for the nearest gateway precedes any for the next one.
        self.assertEqual(addresses, ['198.51.100.1'] * len(self.module.REMOTE_PORTS)
                         + ['198.51.100.2'] * len(self.module.REMOTE_PORTS))

    def test_a_gateway_is_probed_once_not_once_per_port(self):
        pathlib.Path(self.module.PROFILE).write_text(
            ''.join('remote 198.51.100.1 %d\n' % port for port in self.module.REMOTE_PORTS)
            + 'remote 198.51.100.2 80\n')
        self.assertEqual(self.module.current_remotes(), ['198.51.100.1', '198.51.100.2'])

    def test_the_gateway_name_is_not_pinned_to_one_host(self):
        profile = self.select(['203.0.113.9'], ['198.51.100.1'], {'198.51.100.1': 0.1})
        # Pinning a single CN is what stopped failover; the prefix still
        # rejects a certificate that is not a Riseup gateway's.
        self.assertIn('verify-x509-name vpn name-prefix', profile)
        self.assertNotIn('vpn02-par', profile)

    def test_a_silent_gateway_is_abandoned_quickly(self):
        profile = self.select(['203.0.113.9'], ['198.51.100.1'], {'198.51.100.1': 0.1})
        # OpenVPN's 120s default per remote made a dead gateway stall the
        # tunnel for minutes, which is most of what "it is not downloading"
        # looked like from inside the van.
        self.assertIn('connect-timeout %d' % self.module.CONNECT_TIMEOUT, profile)

    def test_a_single_port_profile_is_rewritten_though_it_probes_fine(self):
        """Otherwise the three-port change is dead code.

        The profile written before REMOTE_PORTS grew stays reachable, so the
        helper would report `unchanged` forever -- and the venue that needs
        the alternate ports is the one where port 80 keeps answering, so a
        failed probe would never trigger the rewrite either. Measured
        2026-12-04: the live profile still carried eight remotes, all on 80,
        five days after the fix was written.
        """
        pathlib.Path(self.module.PROFILE).write_text(
            ''.join('remote 198.51.100.%d 80\n' % n for n in (1, 2)))
        profile = self.select(['198.51.100.1', '198.51.100.2'],
                              ['198.51.100.1', '198.51.100.2'],
                              {'198.51.100.1': 0.1, '198.51.100.2': 0.2})
        self.assertEqual(self.stdout, 'updated')
        self.assertIn('remote 198.51.100.1 1194', profile)

    def test_a_profile_already_offering_every_port_is_left_alone(self):
        """And so the second deploy still reports 0 changed."""
        pathlib.Path(self.module.PROFILE).write_text(
            ''.join('remote 198.51.100.1 %d\n' % port
                    for port in self.module.REMOTE_PORTS))
        self.select(['198.51.100.1'], ['198.51.100.1'], {'198.51.100.1': 0.1})
        self.assertEqual(self.stdout, 'unchanged')
        self.write.assert_not_called()

    def test_an_unreadable_profile_does_not_force_a_rebuild(self):
        # still_valid() already rejects a profile it cannot read; this must not
        # rebuild a tunnel it cannot judge.
        self.assertFalse(self.module.profile_ports_are_stale())

    def test_a_partially_updated_profile_counts_as_stale(self):
        # One gateway on three ports and the next on one is what a rewrite
        # interrupted half way would leave behind.
        pathlib.Path(self.module.PROFILE).write_text(
            ''.join('remote 198.51.100.1 %d\n' % port
                    for port in self.module.REMOTE_PORTS)
            + 'remote 198.51.100.2 80\n')
        self.assertTrue(self.module.profile_ports_are_stale())

    def test_current_remotes_reads_every_remote_line(self):
        pathlib.Path(self.module.PROFILE).write_text(
            'client\nproto tcp-client\nremote 198.51.100.1 80\nremote 198.51.100.2 80\nnobind\n')
        self.assertEqual(self.module.current_remotes(), ['198.51.100.1', '198.51.100.2'])

    def test_only_gateways_offering_openvpn_over_tcp_are_candidates(self):
        service = {'gateways': [
            {'ip_address': '198.51.100.1', 'host': 'vpn01-par.riseup.net',
             'capabilities': {'transport': [{'type': 'openvpn', 'protocols': ['tcp', 'udp'], 'ports': ['53', '80', '1194']}]}},
            {'ip_address': '198.51.100.2', 'host': 'vpn02-par.riseup.net',
             'capabilities': {'transport': [{'type': 'openvpn', 'protocols': ['udp'], 'ports': ['1194']}]}},
            {'ip_address': '198.51.100.3', 'host': 'vpn03-par.riseup.net',
             'capabilities': {'transport': [{'type': 'obfs4', 'protocols': ['tcp'], 'ports': ['80']}]}},
            # Offers TCP on an alternate port but not on 80. Usable now that
            # the profile carries every port, and skipped before this.
            {'ip_address': '198.51.100.4', 'host': 'vpn04-par.riseup.net',
             'capabilities': {'transport': [{'type': 'openvpn', 'protocols': ['tcp'], 'ports': ['1194']}]}},
            # TCP, but on no port the profile would ever dial.
            {'ip_address': '198.51.100.5', 'host': 'vpn05-par.riseup.net',
             'capabilities': {'transport': [{'type': 'openvpn', 'protocols': ['tcp'], 'ports': ['8443']}]}},
        ]}
        with patch.object(self.module, 'fetch', return_value=__import__('json').dumps(service).encode()):
            self.assertEqual(self.module.candidates(), ['198.51.100.1', '198.51.100.4'])


class ComingBackOnline(unittest.TestCase):
    """Returning from a long stretch with no uplink.

    Two things go stale off-grid and neither repairs itself: the certificate
    expires (Riseup issues them for ~35 days) and the gateways in the profile
    can all be retired. OpenVPN then retries forever against a profile that
    cannot work, so the download clients stay down.
    """

    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.module.PROFILE = str(pathlib.Path(self.temp.name) / 'profile')
        self.module.PENDING = self.module.PROFILE + '.restart-pending'

    def offline_run(self, material):
        with patch.object(self.module, 'still_valid', return_value=material is not None), \
             patch.object(self.module, 'existing_material', return_value=material), \
             patch.object(self.module, 'current_remotes', return_value=['203.0.113.9']), \
             patch.object(self.module, 'latency', return_value=None), \
             patch.object(self.module, 'candidates', side_effect=OSError('no route to host')), \
             patch.object(self.module, 'write') as write, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        return write, out.getvalue().strip()

    def test_no_uplink_is_not_a_failure_even_once_the_certificate_expired(self):
        write, printed = self.offline_run(material=None)
        # Exiting non-zero would leave a failed unit on the monitoring for as
        # long as the van is parked, which is when a false alert is worst.
        self.assertEqual(printed, 'offline')
        write.assert_not_called()

    def test_no_uplink_leaves_a_still_valid_profile_alone(self):
        write, printed = self.offline_run(material=('CA', 'CERT', 'KEY'))
        self.assertEqual(printed, 'offline')
        write.assert_not_called()

    def test_a_captive_portal_answering_with_html_counts_as_offline(self):
        import json as _json
        with patch.object(self.module, 'still_valid', return_value=False), \
             patch.object(self.module, 'current_remotes', return_value=[]), \
             patch.object(self.module, 'candidates', side_effect=_json.JSONDecodeError('x', '<html>', 0)), \
             patch.object(self.module, 'write') as write, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        self.assertEqual(out.getvalue().strip(), 'offline')
        write.assert_not_called()

    def test_a_changed_api_is_still_reported_loudly(self):
        """Parsed fine but held no usable gateway: somebody needs to know."""
        with patch.object(self.module, 'still_valid', return_value=False), \
             patch.object(self.module, 'current_remotes', return_value=[]), \
             patch.object(self.module, 'candidates', side_effect=ValueError('no gateway advertises OpenVPN over TCP')), \
             patch.object(self.module, 'write') as write:
            with self.assertRaises(ValueError):
                self.module.main()
        write.assert_not_called()

    def test_the_certificate_is_renewed_with_a_long_offline_margin(self):
        pathlib.Path(self.module.PROFILE).write_text(
            '<cert>\n-----BEGIN CERTIFICATE-----\nC\n-----END CERTIFICATE-----\n</cert>\n')
        with patch.object(self.module.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0)) as run:
            self.module.still_valid()
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index('-checkend') + 1], str(self.module.RENEW_WITHIN))
        # The margin IS the off-grid tolerance, so it must stay generous.
        self.assertGreaterEqual(self.module.RENEW_WITHIN, 20 * 24 * 3600)


class EndpointRotation(unittest.TestCase):
    """Failing over when the endpoint accepts the tunnel and routes nothing.

    The 2026-12-10 outage. vpn06-ams completed TLS, pushed a config, brought
    tun0 up on 10.41.0.2/21 and answered ICMP on 10.41.0.1 at 285ms, while
    1.1.1.1:443 and 8.8.8.8:443 both timed out. Gluetun restarted the VPN
    3,499 times in thirteen hours. Every gateway stayed reachable on port 80
    throughout, so reachable() reported the profile healthy and main() printed
    `unchanged` -- which was true of the profile and irrelevant to the tunnel.
    """

    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = pathlib.Path(self.temp.name)
        self.module.PROFILE = str(root / 'profile')
        self.module.PENDING = self.module.PROFILE + '.restart-pending'
        self.module.ENDPOINT_STATE = str(root / 'endpoints.json')
        self.module.ROTATE_STAMP = str(root / 'last-rotate')
        self.module.METRIC_DIR = str(root / 'textfile')
        self.module.METRIC_FILE = self.module.METRIC_DIR + '/media_vpn_endpoint.prom'

    def run_main(self, streak=9, endpoint=('203.0.113.9', 80), internet=True,
                 advertised=('198.51.100.1', '198.51.100.2'), latencies=None,
                 valid=True, restart=None):
        latencies = {a: 0.1 for a in advertised} if latencies is None else latencies
        pathlib.Path(self.module.PROFILE).write_text(
            ''.join('remote %s %d\n' % (endpoint[0], port) for port in self.module.REMOTE_PORTS))
        with patch.object(self.module, 'health', return_value=('unhealthy', streak)), \
             patch.object(self.module, 'still_valid', return_value=valid), \
             patch.object(self.module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(self.module, 'active_endpoint', return_value=endpoint), \
             patch.object(self.module, 'candidates', return_value=list(advertised)), \
             patch.object(self.module, 'latency', side_effect=lambda address, port=None: latencies.get(address)), \
             patch.object(self.module, 'have_internet', return_value=internet), \
             patch.object(self.module, 'reachable', return_value=True), \
             patch.object(self.module, 'container_exists', return_value=True), \
             patch.object(self.module, 'obtain', return_value=('CA', 'CERT', 'KEY')) as obtain, \
             patch.object(self.module, 'write') as write, \
             patch.object(self.module, 'restart_vpn_and_clients',
                          side_effect=restart) as restarted, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        self.write = write
        self.restarted = restarted
        self.obtain = obtain
        self.stdout = out.getvalue().strip()
        return write.call_args.args[0] if write.call_args else None

    def test_a_tunnel_that_routes_nothing_is_rotated_though_every_gateway_is_reachable(self):
        """The regression. reachable() says yes; the tunnel says no."""
        profile = self.run_main()
        self.assertEqual(self.stdout, 'rotated')
        self.assertIsNotNone(profile)
        # It moved off the endpoint that was failing.
        self.assertNotEqual(profile.splitlines()[3].split()[1:], ['203.0.113.9', '80'])
        self.restarted.assert_called_once()

    def test_the_failing_endpoint_is_recorded_before_anything_is_written(self):
        """A run that dies mid-rewrite must not re-elect the same endpoint."""
        self.run_main()
        failed = self.module.endpoint_state()['failed']
        self.assertIn('203.0.113.9:80', failed)
        self.assertEqual(self.module.endpoint_state()['rotations'], 1)

    def test_a_brief_unhealthy_spell_is_not_a_dead_endpoint(self):
        """Gluetun is unhealthy for the two minutes it is given to connect."""
        self.run_main(streak=self.module.UNHEALTHY_STREAK - 1)
        self.assertEqual(self.stdout, 'unchanged')
        self.write.assert_not_called()

    def test_no_uplink_never_rotates(self):
        """Parked off-grid, every endpoint fails alike and none is at fault.

        Rotating here would walk the whole menu penalising endpoints that were
        never broken, and leave the van with a profile ordered by nothing.
        """
        self.run_main(internet=False)
        self.assertEqual(self.stdout, 'offline')
        self.write.assert_not_called()
        self.assertEqual(self.module.endpoint_state()['failed'], {})

    def test_a_rotation_just_done_waits_for_the_next_run(self):
        pathlib.Path(self.module.ROTATE_STAMP).write_text(str(time.time()))
        self.run_main()
        self.assertEqual(self.stdout, 'deferred')
        self.write.assert_not_called()

    def test_an_old_rotation_does_not_block_the_next_one(self):
        pathlib.Path(self.module.ROTATE_STAMP).write_text(
            str(time.time() - self.module.ROTATE_COOLDOWN - 1))
        self.run_main()
        self.assertEqual(self.stdout, 'rotated')

    def test_an_expiring_certificate_is_renewed_rather_than_rotated(self):
        """No endpoint fixes a certificate the tunnel cannot authenticate with."""
        self.run_main(valid=False)
        self.assertNotEqual(self.stdout, 'rotated')
        self.assertEqual(self.module.endpoint_state()['failed'], {})

    def test_a_tunnel_that_never_comes_up_is_not_a_failed_unit(self):
        """Walking a list means most steps do not work. That is not an error."""
        self.run_main(restart=RuntimeError('VPN did not become healthy'))
        self.assertEqual(self.stdout, 'rotated')

    def test_rotation_falls_back_to_the_profile_when_the_api_is_blocked(self):
        """Internet but no API: the ports of the known gateways are still new."""
        pathlib.Path(self.module.PROFILE).write_text('remote 203.0.113.9 80\n')
        with patch.object(self.module, 'health', return_value=('unhealthy', 9)), \
             patch.object(self.module, 'still_valid', return_value=True), \
             patch.object(self.module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(self.module, 'active_endpoint', return_value=('203.0.113.9', 80)), \
             patch.object(self.module, 'candidates', side_effect=OSError), \
             patch.object(self.module, 'latency', return_value=0.1), \
             patch.object(self.module, 'have_internet', return_value=True), \
             patch.object(self.module, 'container_exists', return_value=True), \
             patch.object(self.module, 'write') as write, \
             patch.object(self.module, 'restart_vpn_and_clients'), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        self.assertEqual(out.getvalue().strip(), 'rotated')
        profile = write.call_args.args[0]
        # Same gateway, but no longer on the port that was failing.
        self.assertIn('remote 203.0.113.9 1194', profile)
        self.assertEqual(profile.splitlines()[3], 'remote 203.0.113.9 1194')


class EndpointMemory(unittest.TestCase):
    """What stops rotation re-electing the endpoint it just rejected."""

    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = pathlib.Path(self.temp.name)
        self.module.PROFILE = str(root / 'profile')
        # PENDING is derived from PROFILE at import, so it must be redirected
        # too -- otherwise the renewal path writes its marker next to the real
        # host profile.
        self.module.PENDING = self.module.PROFILE + '.restart-pending'
        self.module.ENDPOINT_STATE = str(root / 'endpoints.json')
        self.module.ROTATE_STAMP = str(root / 'last-rotate')

    def test_a_failed_endpoint_sinks_behind_every_untried_one(self):
        self.module.penalise(('198.51.100.1', 80))
        plan = self.module.endpoint_plan(['198.51.100.1', '198.51.100.2'])
        self.assertEqual(plan[0], ('198.51.100.1', 1194))
        self.assertEqual(plan[-1], ('198.51.100.1', 80))

    def test_latency_order_survives_among_endpoints_that_have_not_failed(self):
        """Rotation must not cost throughput when it has no reason to."""
        plan = self.module.endpoint_plan(['198.51.100.1', '198.51.100.2'])
        self.assertEqual([address for address, _ in plan[:len(self.module.REMOTE_PORTS)]],
                         ['198.51.100.1'] * len(self.module.REMOTE_PORTS))

    def test_the_longest_ago_failure_is_retried_first(self):
        now = time.time()
        self.module.save_endpoint_state({'failed': {
            '198.51.100.1:80': now - 60,
            '198.51.100.2:80': now - 3600,
        }, 'rotations': 2})
        plan = self.module.endpoint_plan(['198.51.100.1', '198.51.100.2'])
        failed = [item for item in plan if item in [('198.51.100.1', 80), ('198.51.100.2', 80)]]
        self.assertEqual(failed[0], ('198.51.100.2', 80))

    def test_a_failure_expires_so_a_repaired_gateway_is_tried_again(self):
        """89.187.173.174 carried this van at 12:19 and was dead by 13:14."""
        self.module.save_endpoint_state({'failed': {
            '198.51.100.1:80': time.time() - self.module.ENDPOINT_PENALTY - 1,
        }, 'rotations': 1})
        plan = self.module.endpoint_plan(['198.51.100.1', '198.51.100.2'])
        self.assertEqual(plan[0], ('198.51.100.1', 80))

    def test_everything_having_failed_is_not_a_reason_to_stop(self):
        """A venue blocking every transport must not freeze the order.

        The nearest endpoint is given the most recent failure on purpose: with
        the memory still applied it would sink to the very back and the van
        would keep retrying in the order its last bad venue dictated. Once
        every endpoint has failed the memory discriminates nothing, so it is
        dropped and latency order returns.
        """
        now = time.time()
        addresses = ['198.51.100.1', '198.51.100.2']
        failed = {'%s:%d' % (address, port): now - 3600
                  for address in addresses for port in self.module.REMOTE_PORTS}
        failed['198.51.100.1:80'] = now
        self.module.save_endpoint_state({'failed': failed, 'rotations': 6})
        plan = self.module.endpoint_plan(addresses)
        self.assertEqual(plan[0], ('198.51.100.1', 80))
        self.assertEqual(len(plan), len(addresses) * len(self.module.REMOTE_PORTS))

    def test_a_corrupt_state_file_is_not_fatal(self):
        pathlib.Path(self.module.ENDPOINT_STATE).write_text('{not json')
        self.assertEqual(self.module.endpoint_state(), {'failed': {}, 'rotations': 0})

    def test_a_certificate_renewal_does_not_re_elect_a_failed_endpoint(self):
        """The 13:14 rewrite on 2026-12-10, which undid its own diagnosis.

        rank() orders by latency, and the broken gateway was the nearest, so
        the profile written during renewal pointed straight back at it.
        """
        self.module.penalise(('198.51.100.1', 80))
        pathlib.Path(self.module.PROFILE).write_text('remote 203.0.113.9 80\n')
        with patch.object(self.module, 'still_valid', return_value=True), \
             patch.object(self.module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(self.module, 'profile_ports_are_stale', return_value=False), \
             patch.object(self.module, 'tunnel_is_healthy', return_value=False), \
             patch.object(self.module, 'reachable', return_value=False), \
             patch.object(self.module, 'have_internet', return_value=True), \
             patch.object(self.module, 'candidates', return_value=['198.51.100.1', '198.51.100.2']), \
             patch.object(self.module, 'latency', side_effect=lambda a, port=None: {'198.51.100.1': 0.1, '198.51.100.2': 0.4}[a]), \
             patch.object(self.module, 'restarted_recently', return_value=True), \
             patch.object(self.module, 'write') as write, \
             contextlib.redirect_stdout(io.StringIO()):
            self.module.main()
        profile = write.call_args.args[0]
        # The nearest gateway still leads the gateway order, but not on the
        # port that was failing.
        self.assertEqual(profile.splitlines()[3], 'remote 198.51.100.1 1194')


class TunnelHealth(unittest.TestCase):
    """Reading the one judge that was never consulted."""

    def setUp(self):
        self.module = load(stub_health=False)

    def test_the_failing_streak_is_read_not_just_the_status(self):
        with patch.object(self.module.subprocess, 'check_output', return_value='unhealthy 611\n'):
            self.assertEqual(self.module.health(), ('unhealthy', 611))
            self.assertTrue(self.module.tunnel_is_failing())

    def test_a_healthy_tunnel_is_never_failing(self):
        with patch.object(self.module.subprocess, 'check_output', return_value='healthy 0\n'):
            self.assertTrue(self.module.tunnel_is_healthy())
            self.assertFalse(self.module.tunnel_is_failing())

    def test_a_container_without_a_healthcheck_is_not_a_crash(self):
        with patch.object(self.module.subprocess, 'check_output', return_value='\n'):
            self.assertEqual(self.module.health(), (None, 0))
            self.assertFalse(self.module.tunnel_is_failing())

    def test_a_missing_container_is_not_a_crash(self):
        with patch.object(self.module.subprocess, 'check_output', side_effect=OSError):
            self.assertEqual(self.module.health(), (None, 0))

    def test_a_healthy_tunnel_settles_liveness_without_probing_a_gateway(self):
        """Eight handshakes to Riseup every two minutes would be the cost."""
        module = load()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        module.PROFILE = str(pathlib.Path(temp.name) / 'profile')
        module.PENDING = module.PROFILE + '.restart-pending'
        pathlib.Path(module.PROFILE).write_text('remote 203.0.113.9 80\n')
        with patch.object(module, 'health', return_value=('healthy', 0)), \
             patch.object(module, 'still_valid', return_value=True), \
             patch.object(module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(module, 'profile_ports_are_stale', return_value=False), \
             patch.object(module, 'reachable') as reachable, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            module.main()
        self.assertEqual(out.getvalue().strip(), 'unchanged')
        reachable.assert_not_called()


class ActiveEndpoint(unittest.TestCase):
    """What Gluetun is doing, not what the profile asked for."""

    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.module.PROFILE = str(pathlib.Path(self.temp.name) / 'profile')

    def test_gluetuns_own_rendered_config_wins_over_the_profile(self):
        """They differ by exactly the remotes Gluetun discarded."""
        pathlib.Path(self.module.PROFILE).write_text('remote 198.51.100.1 80\n')
        with patch.object(self.module.subprocess, 'check_output',
                          return_value='client\nremote 203.0.113.9 1194\ndev tun0\n'):
            self.assertEqual(self.module.active_endpoint(), ('203.0.113.9', 1194))

    def test_the_profile_answers_when_the_container_cannot_be_reached(self):
        pathlib.Path(self.module.PROFILE).write_text('client\nremote 198.51.100.1 53\n')
        with patch.object(self.module.subprocess, 'check_output', side_effect=OSError):
            self.assertEqual(self.module.active_endpoint(), ('198.51.100.1', 53))

    def test_remote_cert_tls_is_not_mistaken_for_a_remote(self):
        """`remote-cert-tls server` sits above the remote lines in target.ovpn."""
        pathlib.Path(self.module.PROFILE).write_text('')
        with patch.object(self.module.subprocess, 'check_output',
                          return_value='remote-cert-tls server\nremote 203.0.113.9 80\n'):
            self.assertEqual(self.module.active_endpoint(), ('203.0.113.9', 80))

    def test_nothing_anywhere_is_not_a_crash(self):
        pathlib.Path(self.module.PROFILE).write_text('')
        with patch.object(self.module.subprocess, 'check_output', side_effect=OSError):
            self.assertIsNone(self.module.active_endpoint())


class EndpointMetrics(unittest.TestCase):
    """Making a stuck tunnel visible, which is what was missing."""

    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = pathlib.Path(self.temp.name)
        self.module.PROFILE = str(root / 'profile')
        self.module.ENDPOINT_STATE = str(root / 'endpoints.json')
        self.textfile = root / 'textfile'
        self.module.METRIC_DIR = str(self.textfile)
        self.module.METRIC_FILE = str(self.textfile / 'media_vpn_endpoint.prom')
        pathlib.Path(self.module.PROFILE).write_text('remote 203.0.113.9 80\n')

    def emit(self, state):
        self.textfile.mkdir()
        with patch.object(self.module, 'active_endpoint', return_value=('203.0.113.9', 80)):
            self.module.emit_metrics(state)
        return pathlib.Path(self.module.METRIC_FILE).read_text()

    def test_a_stuck_tunnel_is_reported_as_failing(self):
        self.assertIn('frey_vpn_tunnel_failing 1', self.emit('stuck'))

    def test_an_off_grid_van_is_not_reported_as_failing(self):
        """Otherwise the critical alert fires at every campsite with no wifi."""
        self.assertIn('frey_vpn_tunnel_failing 0', self.emit('offline'))

    def test_the_endpoint_in_use_is_published(self):
        text = self.emit('ok')
        self.assertIn('address="203.0.113.9"', text)
        self.assertIn('port="80"', text)

    def test_rotations_are_counted_across_runs(self):
        self.module.penalise(('203.0.113.9', 80))
        self.module.penalise(('203.0.113.9', 1194))
        self.assertIn('frey_vpn_endpoint_rotations_total 2', self.emit('stuck'))

    def test_nothing_is_written_when_monitoring_is_off(self):
        with patch.object(self.module, 'active_endpoint', return_value=None):
            self.module.emit_metrics('ok')
        self.assertFalse(self.textfile.exists())


class StatusReport(unittest.TestCase):
    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = pathlib.Path(self.temp.name)
        self.module.PROFILE = str(root / 'profile')
        self.module.ENDPOINT_STATE = str(root / 'endpoints.json')
        self.module.ROTATE_STAMP = str(root / 'last-rotate')
        pathlib.Path(self.module.PROFILE).write_text('remote 203.0.113.9 80\n')

    def test_status_names_the_endpoint_and_the_verdict(self):
        """`status` answered `unchanged` during the outage, which was useless."""
        with patch.object(self.module, 'health', return_value=('unhealthy', 611)), \
             patch.object(self.module, 'active_endpoint', return_value=('203.0.113.9', 80)), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.status()
        text = out.getvalue()
        self.assertIn('203.0.113.9:80', text)
        self.assertIn('cannot carry traffic', text)
        self.assertIn('611', text)

    def test_status_changes_nothing(self):
        with patch.object(self.module, 'health', return_value=('unhealthy', 611)), \
             patch.object(self.module, 'active_endpoint', return_value=('203.0.113.9', 80)), \
             patch.object(self.module, 'write') as write, \
             patch.object(self.module, 'restart_vpn_and_clients') as restarted, \
             patch.object(self.module, 'penalise') as penalised, \
             contextlib.redirect_stdout(io.StringIO()):
            self.module.status()
        write.assert_not_called()
        restarted.assert_not_called()
        penalised.assert_not_called()


class UplinkDispatcherHook(unittest.TestCase):
    """The hook is what turns "internet came back" into a reconnect at once.

    Without it, recovery waits for the timer even though everything needed to
    fix the tunnel is already available.
    """

    def setUp(self):
        source = pathlib.Path(__file__).parents[1] / 'templates' / '88-frey-riseup-renew.j2'
        rendered = Template(source.read_text()).render(network_gateway={'upstream': {'interface': 'wlan1'}})
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = pathlib.Path(self.temp.name)
        self.hook = root / 'hook'
        self.hook.write_text(rendered)
        self.calls = root / 'calls'
        stub = root / 'bin'
        stub.mkdir()
        systemd_run = stub / 'systemd-run'
        systemd_run.write_text('#!/bin/sh\nprintf "%%s\\n" "$*" >> %s\n' % self.calls)
        systemd_run.chmod(0o755)
        import os as _os
        self.env = dict(_os.environ, PATH='%s:%s' % (stub, _os.environ['PATH']))

    def dispatch(self, iface, action):
        import subprocess as _subprocess
        _subprocess.run(['sh', str(self.hook), iface, action], env=self.env, check=True)
        return self.calls.read_text() if self.calls.exists() else ''

    def test_the_uplink_coming_up_reconnects_the_tunnel(self):
        self.assertIn('frey-riseup-renew --restart', self.dispatch('wlan1', 'up'))

    def test_a_connectivity_verdict_change_reconnects_on_any_interface(self):
        # How a captive portal sign-in, or a dead backhaul behind an
        # already-associated AP, finally announces itself.
        self.assertIn('--restart', self.dispatch('eth0', 'connectivity-change'))

    def test_a_new_lease_reconnects(self):
        self.assertIn('--restart', self.dispatch('wlan1', 'dhcp4-change'))

    def test_the_ap_radio_is_ignored(self):
        # wlan0 is FreyHub itself; a client joining it says nothing about
        # internet, and reacting would probe gateways for nothing.
        self.assertEqual(self.dispatch('wlan0', 'up'), '')

    def test_losing_the_uplink_does_nothing(self):
        self.assertEqual(self.dispatch('wlan1', 'down'), '')

    def test_unrelated_actions_do_nothing(self):
        self.assertEqual(self.dispatch('wlan1', 'pre-up'), '')

    def test_the_work_is_handed_off_without_blocking(self):
        # Dispatcher scripts run serially; blocking here delays every other
        # hook and NetworkManager's own event handling.
        self.assertIn('--no-block', self.dispatch('wlan1', 'up'))


class ReconnectGuards(unittest.TestCase):
    """What stops a rebuild from happening when it should not.

    A rebuild is never free: every download client restarts, and while Gluetun
    is unhealthy Traefik drops the routers whose labels live on it, so
    qBittorrent and Prowlarr 404 for the duration.
    """

    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = pathlib.Path(self.temp.name)
        self.module.PROFILE = str(root / 'profile')
        self.module.PENDING = self.module.PROFILE + '.restart-pending'
        self.module.LOCK = str(root / 'lock')
        self.module.STAMP = str(root / 'stamp')

    def restart_run(self, exists=True, current=False, recent=False):
        """A --restart run against a profile whose gateways are reachable."""
        with patch.object(self.module, 'still_valid', return_value=True), \
             patch.object(self.module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(self.module, 'current_remotes', return_value=['198.51.100.1']), \
             patch.object(self.module, 'latency', return_value=0.1), \
             patch.object(self.module, 'container_exists', return_value=exists), \
             patch.object(self.module, 'tunnel_is_current', return_value=current), \
             patch.object(self.module, 'restarted_recently', return_value=recent), \
             patch.object(self.module, 'restart_vpn_and_clients') as restart, \
             patch.object(self.module.sys, 'argv', ['frey-riseup-renew', '--restart']), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        return restart, out.getvalue().strip()

    def test_a_missing_tunnel_is_not_an_error_mid_first_install(self):
        pathlib.Path(self.module.PENDING).write_text('')
        restart, printed = self.restart_run(exists=False)
        restart.assert_not_called()
        self.assertEqual(printed, 'unchanged')
        # Nothing to reconnect yet, so the marker must survive for later.
        self.assertTrue(pathlib.Path(self.module.PENDING).exists())

    def test_a_tunnel_already_holding_the_profile_clears_the_stale_marker(self):
        pathlib.Path(self.module.PENDING).write_text('')
        restart, printed = self.restart_run(current=True)
        restart.assert_not_called()
        self.assertEqual(printed, 'unchanged')
        self.assertFalse(pathlib.Path(self.module.PENDING).exists())

    def test_a_stale_tunnel_is_reconnected(self):
        pathlib.Path(self.module.PENDING).write_text('')
        restart, printed = self.restart_run()
        restart.assert_called_once_with()
        self.assertEqual(printed, 'reconnected')

    def test_a_current_tunnel_with_no_marker_does_not_restart(self):
        restart, printed = self.restart_run()
        # The second deploy must report 0 changed and leave the tunnel alone.
        restart.assert_not_called()
        self.assertEqual(printed, 'unchanged')

    def test_a_rebuild_just_done_defers_instead_of_repeating(self):
        pathlib.Path(self.module.PENDING).write_text('')
        restart, printed = self.restart_run(recent=True)
        restart.assert_not_called()
        self.assertEqual(printed, 'deferred')
        # Deferred, not dropped: the marker is what makes the next run do it.
        self.assertTrue(pathlib.Path(self.module.PENDING).exists())

    def test_a_flapping_uplink_does_not_look_like_dead_gateways(self):
        """The fix for 2026-11-18: 47 lease losses, 8 healthy gateways.

        The hook fires the instant the uplink returns, so the gateway probe
        can fail while the API fetch a moment later succeeds. Believing the
        probe rewrote the profile and rebuilt the tunnel for nothing.
        """
        with patch.object(self.module, 'still_valid', return_value=True), \
             patch.object(self.module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(self.module, 'current_remotes', return_value=['198.51.100.1']), \
             patch.object(self.module, 'latency', return_value=None), \
             patch.object(self.module, 'have_internet', return_value=False), \
             patch.object(self.module, 'candidates') as candidates, \
             patch.object(self.module, 'write') as write, \
             patch.object(self.module, 'restart_vpn_and_clients') as restart, \
             patch.object(self.module.sys, 'argv', ['frey-riseup-renew', '--restart']), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        self.assertEqual(out.getvalue().strip(), 'offline')
        candidates.assert_not_called()
        write.assert_not_called()
        restart.assert_not_called()

    def test_unreachable_gateways_with_a_working_uplink_are_really_dead(self):
        """The other side of that judgement, which must still work."""
        with patch.object(self.module, 'still_valid', return_value=True), \
             patch.object(self.module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(self.module, 'current_remotes', return_value=['203.0.113.9']), \
             patch.object(self.module, 'latency', side_effect=lambda a, port=None: None if a == '203.0.113.9' else 0.1), \
             patch.object(self.module, 'have_internet', return_value=True), \
             patch.object(self.module, 'candidates', return_value=['198.51.100.1']), \
             patch.object(self.module, 'restarted_recently', return_value=False), \
             patch.object(self.module, 'write') as write, \
             patch.object(self.module, 'container_exists', return_value=True), \
             patch.object(self.module, 'restart_vpn_and_clients') as restart, \
             patch.object(self.module.sys, 'argv', ['frey-riseup-renew', '--restart']), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        self.assertEqual(out.getvalue().strip(), 'updated')
        self.assertIn('remote 198.51.100.1 80', write.call_args.args[0])
        restart.assert_called_once_with()

    def test_internet_is_probed_by_ip_not_hostname(self):
        # A hostname would make "do we have internet" depend on DNS, which is
        # one of the things that breaks when the uplink moves.
        for address in self.module.INTERNET_PROBES:
            ipaddress.ip_address(address)
        self.assertNotIn('9.9.9.9', self.module.INTERNET_PROBES)

    def test_only_one_instance_runs_at_a_time(self):
        """Several invocations land within seconds on a flapping uplink."""
        holder = open(self.module.LOCK, 'w', encoding='utf-8')
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.object(self.module, 'main') as inner, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.locked_main()
        # A duplicate trigger is not a fault, so it says so and exits 0.
        inner.assert_not_called()
        self.assertEqual(out.getvalue().strip(), 'busy')

    def test_the_lock_is_released_for_the_next_run(self):
        with patch.object(self.module, 'main') as inner, contextlib.redirect_stdout(io.StringIO()):
            self.module.locked_main()
            self.module.locked_main()
        self.assertEqual(inner.call_count, 2)

    def test_a_restart_is_stamped_so_the_cooldown_can_see_it(self):
        self.assertFalse(self.module.restarted_recently())
        self.module.stamp()
        self.assertTrue(self.module.restarted_recently())


if __name__ == '__main__':
    unittest.main()


class StrandedClients(unittest.TestCase):
    """Clients left in the network namespace a Gluetun restart abandoned.

    This is the fault nothing in the stack reports. Every container stays Up
    (healthy), because each healthcheck talks to 127.0.0.1 inside the stale
    namespace and that still answers. Traefik returns 502 rather than 404 --
    the router exists, Gluetun being healthy, it is just listening somewhere
    else -- and frey-media-gate reads that 502 as "qBittorrent login failed"
    and refuses to resume. What the van sees is nothing downloading, with no
    error anywhere naming a cause.
    """

    def setUp(self):
        self.module = load()

    def seen(self, mapping):
        return patch.object(self.module, 'network_namespace',
                            side_effect=lambda name: mapping.get(name))

    @staticmethod
    def all_sharing(module, namespace='net:[1]'):
        return {name: namespace for name in ['gluetun'] + module.CLIENTS}

    def test_the_namespace_is_read_from_proc_not_from_docker(self):
        """docker inspect cannot see this fault.

        A restarted container keeps its ID, so every client's
        `container:<id>` NetworkMode still agrees while the namespace behind
        it has been replaced. The inode is the only honest comparison.
        """
        with patch.object(self.module.subprocess, 'check_output', return_value='4242\n'), \
             patch.object(self.module.os, 'readlink', return_value='net:[99]') as readlink:
            self.assertEqual(self.module.network_namespace('qbittorrent'), 'net:[99]')
        readlink.assert_called_once_with('/proc/4242/ns/net')

    def test_a_container_that_is_not_running_has_no_namespace(self):
        with patch.object(self.module.subprocess, 'check_output', return_value='0\n'):
            self.assertIsNone(self.module.network_namespace('qbittorrent'))

    def test_clients_sharing_the_tunnel_namespace_are_not_stranded(self):
        with self.seen(self.all_sharing(self.module)):
            self.assertEqual(self.module.stranded_clients(), [])

    def test_a_client_left_behind_is_detected(self):
        mapping = self.all_sharing(self.module)
        mapping['qbittorrent'] = 'net:[2]'
        with self.seen(mapping):
            self.assertEqual(self.module.stranded_clients(), ['qbittorrent'])

    def test_a_stopped_client_is_not_stranded(self):
        # frey-media-gate stops some of these on purpose when the van is
        # off-grid; recreating one would start it behind the gate's back.
        mapping = self.all_sharing(self.module)
        mapping['prowlarr'] = None
        with self.seen(mapping):
            self.assertEqual(self.module.stranded_clients(), [])

    def test_no_tunnel_yet_means_nothing_to_compare_against(self):
        # A first install, mid-deploy: Compose has not created Gluetun.
        with self.seen({}):
            self.assertEqual(self.module.stranded_clients(), [])

    def test_a_stranded_client_is_repaired_on_an_ordinary_run(self):
        """The repair runs on the hourly timer, not only on a reconnect.

        A stranded client cannot repair itself, and the one code path that
        used to strand it is no longer the only way to get there -- a manual
        `docker restart gluetun`, an OOM kill, or a run killed mid-rebuild all
        still can.
        """
        with patch.object(self.module, 'stranded_clients', return_value=['qbittorrent']), \
             patch.object(self.module, 'recreate_clients') as recreate, \
             patch.object(self.module.sys, 'argv', ['frey-riseup-renew']), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        recreate.assert_called_once_with()
        self.assertEqual(out.getvalue().strip(), 'rejoined')

    def test_an_intact_namespace_recreates_nothing(self):
        """Or the timer would restart every download client once an hour."""
        with patch.object(self.module, 'stranded_clients', return_value=[]), \
             patch.object(self.module, 'recreate_clients') as recreate, \
             patch.object(self.module, 'still_valid', return_value=True), \
             patch.object(self.module, 'existing_material', return_value=('CA', 'CERT', 'KEY')), \
             patch.object(self.module, 'current_remotes', return_value=['198.51.100.1']), \
             patch.object(self.module, 'latency', return_value=0.1), \
             patch.object(self.module.sys, 'argv', ['frey-riseup-renew']), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.main()
        recreate.assert_not_called()
        self.assertEqual(out.getvalue().strip(), 'unchanged')


class ManualRotation(unittest.TestCase):
    """`frey-riseup-renew rotate`, the way off a healthy-but-useless exit.

    rotate() was only ever reachable behind tunnel_is_failing(), so an exit
    Gluetun calls healthy could not be left however badly it behaved. Measured
    2026-12-21: 89.187.173.174:80 passed every probe in this file while
    blackholing AudioBookBay's 176.97.124.219 completely, and the audiobook
    pipeline sat dead behind `verdict: ok`.
    """

    def setUp(self):
        self.module = load()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = pathlib.Path(self.temp.name)
        self.module.PROFILE = str(root / 'profile')
        self.module.PENDING = self.module.PROFILE + '.restart-pending'
        self.module.LOCK = str(root / 'lock')
        self.module.STAMP = str(root / 'stamp')

    def run_rotate(self, internet=True, valid=True):
        with patch.object(self.module, 'have_internet', return_value=internet), \
             patch.object(self.module, 'still_valid', return_value=valid), \
             patch.object(self.module, 'rotate', return_value='rotated') as rotate, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.module.locked_rotate()
        return rotate, out.getvalue().strip()

    def test_a_healthy_tunnel_is_still_rotated_when_asked(self):
        """The whole point: the automatic path refuses this case."""
        rotate, printed = self.run_rotate()
        rotate.assert_called_once_with()
        self.assertEqual(printed, 'rotated')

    def test_the_cooldown_does_not_block_a_person(self):
        """A human naming the verb knows something the probes cannot see."""
        with patch.object(self.module, 'rotated_recently', return_value=True):
            rotate, printed = self.run_rotate()
        rotate.assert_called_once_with()
        self.assertEqual(printed, 'rotated')

    def test_off_grid_rotates_nothing(self):
        """Every endpoint fails alike with no uplink; rotating burns the menu."""
        rotate, printed = self.run_rotate(internet=False)
        rotate.assert_not_called()
        self.assertEqual(printed, 'offline')

    def test_an_expiring_certificate_is_not_an_endpoint_problem(self):
        rotate, printed = self.run_rotate(valid=False)
        rotate.assert_not_called()
        self.assertEqual(printed, 'incomplete')

    def test_a_scheduled_run_holding_the_lock_is_not_joined(self):
        """Two concurrent rebuilds is the one thing the lock prevents."""
        holder = open(self.module.LOCK, 'w', encoding='utf-8')
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rotate, printed = self.run_rotate()
        rotate.assert_not_called()
        self.assertEqual(printed, 'busy')

    def test_the_lock_is_released_afterwards(self):
        self.run_rotate()
        self.run_rotate()
        holder = open(self.module.LOCK, 'w', encoding='utf-8')
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_the_verb_does_not_fall_through_to_an_ordinary_run(self):
        """`status` used to fall through and printed `unchanged` for hours.

        A rotation that then ran main() would rewrite the profile by the
        ordinary rules, and endpoint_plan() would be free to re-elect the very
        endpoint just penalised.
        """
        with patch.object(self.module, 'have_internet', return_value=True), \
             patch.object(self.module, 'still_valid', return_value=True), \
             patch.object(self.module, 'rotate', return_value='rotated'), \
             patch.object(self.module, 'main') as inner, \
             contextlib.redirect_stdout(io.StringIO()):
            self.module.locked_rotate()
        inner.assert_not_called()
