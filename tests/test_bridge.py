import importlib.util
import json
import io
import logging
import re
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import jinja2
import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('bridge', ROOT / 'thermowatt-heater/thermowatt_bridge.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def response(body, code=200, headers=None):
    result = requests.Response()
    result.status_code = code
    result._content = json.dumps(body).encode()
    result.headers.update(headers or {})
    return result


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / 'config.json')
        self.addCleanup(patch.stopall)
        patch.object(bridge, 'CONFIG_FILE', self.path).start()
        patch.object(bridge.mqtt, 'Client', return_value=MagicMock()).start()
        self.b = bridge.MyThermowattBridge()
        # Synthetic identities for protocol tests; unrelated to any installation.
        self.b.config['devices'] = {'fixture_a': {'name': 'Fixture A', 'last_setpoint': 60},
                                    'fixture_b': {'name': 'Fixture B'}}
        self.b.session = MagicMock()
        self.b.session.headers = {}

    def publications(self, suffix):
        return [call for call in self.b.mqtt_client.publish.call_args_list
                if call.args[0].endswith(suffix)]

    def valid(self):
        return {'success': True, 'result': {'T_Avg': '43.3', 'T_SetPoint': '60',
                                            'Cmd': '9', 'WaterHeaterSts': '1'}}

    def test_log_formatter_uses_utc_with_milliseconds(self):
        record = logging.LogRecord('test', logging.WARNING, '', 0, 'hello', (), None)
        record.created = 946684800.125
        formatted = bridge.UTCFormatter('%(asctime)s %(levelname)s %(message)s').format(record)
        self.assertEqual(formatted, '2000-01-01T00:00:00.125Z WARNING hello')

    def test_logging_configuration_is_idempotent_and_timestamps_output(self):
        handlers = bridge.LOGGER.handlers[:]
        level, propagate = bridge.LOGGER.level, bridge.LOGGER.propagate
        self.addCleanup(setattr, bridge.LOGGER, 'handlers', handlers)
        self.addCleanup(setattr, bridge.LOGGER, 'propagate', propagate)
        self.addCleanup(bridge.LOGGER.setLevel, level)
        stream = io.StringIO()
        with patch.object(bridge.sys, 'stdout', stream):
            bridge.configure_logging()
            bridge.configure_logging()
            bridge.LOGGER.info('[BRIDGE] started')
        self.assertEqual(len(stream.getvalue().splitlines()), 1)
        self.assertRegex(stream.getvalue(), r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z INFO \[BRIDGE\] started')

    def test_http_failure_logs_context_duration_without_secrets(self):
        secret = 'secret-token-do-not-log'
        self.b.session.request.side_effect = requests.Timeout('https://cloud/?token=' + secret)
        with self.assertLogs(bridge.LOGGER, level='INFO') as logs, \
             patch.object(bridge.time, 'monotonic', side_effect=[10, 12.5, 13]):
            self.assertFalse(self.b.poll_status('fixture_b'))
        output = '\n'.join(logs.output)
        self.assertIn('Fixture B (fixture_b) GET /status; status=none duration=2.500s reason=request timed out', output)
        self.assertIn('[STATUS] Fixture B (fixture_b): failed: request timed out', output)
        self.assertNotIn(secret, output)

    def test_http_200_application_failure_and_recovery_are_distinct(self):
        secret = 'secret-response-do-not-log'
        self.b.session.request.return_value = response({'success': False, 'error': secret})
        with self.assertLogs(bridge.LOGGER, level='INFO') as failed:
            self.assertFalse(self.b.poll_status('fixture_b'))
        self.assertIn('status=200', '\n'.join(failed.output))
        self.assertIn('[STATUS] Fixture B (fixture_b): failed:', '\n'.join(failed.output))
        self.assertNotIn(secret, '\n'.join(failed.output))
        self.b.session.request.return_value = response(self.valid())
        with self.assertLogs(bridge.LOGGER, level='INFO') as recovered:
            self.assertTrue(self.b.poll_status('fixture_b'))
        self.assertIn('[RECOVERY] Fixture B (fixture_b): fresh status received;', '\n'.join(recovered.output))

    def test_http_error_logs_status_without_response_body(self):
        self.b.session.request.return_value = response({'error': 'private response'}, 503)
        with self.assertLogs(bridge.LOGGER, level='INFO') as logs:
            self.assertFalse(self.b.poll_status('fixture_a'))
        output = '\n'.join(logs.output)
        self.assertIn('Fixture A (fixture_a) GET /status; status=503', output)
        self.assertIn('reason=HTTP error', output)
        self.assertNotIn('private response', output)
        self.assertFalse(self.publications('/STATUS'))

    def test_login_logs_endpoint_without_credentials_or_tokens(self):
        self.b.session.post.return_value = response({'result': {
            'accessToken': 'secret-access', 'refreshToken': 'secret-refresh'}})
        with patch.object(bridge, 'EMAIL', 'private@example.com'), \
             patch.object(bridge, 'PASSWORD', 'secret-password'), \
             self.assertLogs(bridge.LOGGER, level='INFO') as logs:
            self.b.login()
        output = '\n'.join(logs.output)
        self.assertIn('Bridge POST /login; status=200', output)
        for secret in ('private@example.com', 'secret-password', 'secret-access', 'secret-refresh'):
            self.assertNotIn(secret, output)

    def test_recovery_duration_survives_repeated_failures_and_wall_clock_changes(self):
        with self.assertLogs(bridge.LOGGER, level='INFO') as logs:
            self.b.availability('fixture_a', True)
            with patch.object(bridge.time, 'monotonic', return_value=100):
                self.b.availability('fixture_a', False)
            with patch.object(bridge.time, 'monotonic', return_value=250):
                self.b.availability('fixture_a', False)
            with patch.object(bridge.time, 'monotonic', return_value=402.5), \
                 patch.object(bridge.time, 'time', return_value=1):
                self.b.availability('fixture_a', True)
            self.b.availability('fixture_a', True)
        self.assertEqual(sum('data unavailable' in line and '[AVAILABILITY]' in line for line in logs.output), 1)
        self.assertEqual(sum('[RECOVERY]' in line for line in logs.output), 1)
        self.assertIn('data unavailable for 302.5s', '\n'.join(logs.output))

    def test_auth_retry_logs_each_http_attempt_without_credentials(self):
        self.b.session.request.side_effect = [response({}, 401), response(self.valid())]
        self.b.session.post.return_value = response({'result': {
            'accessToken': 'secret-access', 'refreshToken': 'secret-refresh'}})
        self.b.config['refresh_token'] = 'secret-refresh'
        with self.assertLogs(bridge.LOGGER, level='INFO') as logs:
            self.assertTrue(self.b.poll_status('fixture_a'))
        output = '\n'.join(logs.output)
        self.assertEqual(sum('[HTTP]' in line for line in logs.output), 3)
        self.assertIn('status=401', output)
        self.assertIn('POST /refresh; status=200', output)
        self.assertNotIn('secret-access', output)
        self.assertNotIn('secret-refresh', output)

    def test_daily_limit_in_http_200_preserves_status_and_blocks_all_requests(self):
        self.b.session.request.return_value = response({'success': False, 'error': 'Daily request limit exceeded'})
        self.assertFalse(self.b.poll_status('fixture_a'))
        self.assertFalse(self.publications('/STATUS'))
        self.assertGreater(self.b.config['blocked_until'], bridge.time.time() + 86390)
        self.assertFalse(self.b.poll_status('fixture_b'))
        self.assertEqual(self.b.session.request.call_count, 1)
        offline = {c.args[0] for c in self.publications('/availability') if c.args[1] == 'offline'}
        self.assertEqual(offline, {'P/fixture_a/availability', 'P/fixture_b/availability'})
        # Restarting preserves the pause; login also cannot bypass it.
        restarted = bridge.MyThermowattBridge()
        restarted.session = MagicMock()
        with self.assertRaises(RuntimeError):
            restarted.login()
        restarted.session.post.assert_not_called()

    def test_http_429_honours_retry_after(self):
        with self.assertRaises(RuntimeError):
            self.b._validate(response({}, 429, {'Retry-After': '7200'}))
        self.assertGreater(self.b.config['blocked_until'], bridge.time.time() + 7190)

    def test_http_429_date_retry_after(self):
        from email.utils import formatdate
        date = formatdate(bridge.time.time() + 8000, usegmt=True)
        with self.assertRaises(RuntimeError):
            self.b._validate(response({}, 429, {'Retry-After': date}))
        self.assertGreater(self.b.config['blocked_until'], bridge.time.time() + 7990)

    def test_valid_reading_publishes_real_temperatures_and_heating(self):
        self.b.session.request.return_value = response(self.valid())
        self.assertTrue(self.b.poll_status('fixture_a'))
        status = json.loads(self.publications('/STATUS')[0].args[1])['result']
        self.assertEqual(status['T_Avg'], '43.3')
        self.assertEqual(status['T_SetPoint'], '60')
        self.assertTrue(status['heating'])
        self.assertIn('last_successful_update', status)
        self.assertEqual(self.b.config['devices']['fixture_a']['last_setpoint'], 60)
        self.assertEqual(self.publications('/availability')[-1].args[1], 'online')

    def test_bad_status_never_publishes_zero_or_replaces_retained_reading(self):
        for body in ({'success': False}, {}, {'result': {}},
                     {'result': {'T_Avg': None}},
                     {'result': dict(self.valid()['result'], T_Avg='nan')},
                     {'result': dict(self.valid()['result'], T_SetPoint=True)}):
            with self.subTest(body=body):
                self.b.session.request.return_value = response(body)
                self.assertFalse(self.b.poll_status('fixture_a'))
                self.assertFalse(self.publications('/STATUS'))

    def test_timeout_marks_unavailable(self):
        self.b.session.request.side_effect = requests.Timeout()
        self.assertFalse(self.b.poll_status('fixture_a'))
        self.assertEqual(self.publications('/availability')[-1].args[1], 'offline')
        self.assertEqual(self.b.session.request.call_args.kwargs['timeout'], (10, 30))

    def test_rejected_command_never_fakes_success(self):
        self.b.session.request.return_value = response({'success': False, 'error': 'Wrong mode'})
        self.b.process_command('fixture_a', 'TEMP', '55')
        self.assertEqual(self.b.config['devices']['fixture_a']['last_setpoint'], 60)
        self.assertFalse(self.publications('/STATUS'))
        # The real state is re-polled at once, without marking the heater unavailable.
        self.assertLessEqual(self.b.pending_commands['fixture_a'], bridge.time.time())
        self.assertFalse(self.publications('/availability'))

    def test_accepted_command_waits_for_real_status(self):
        self.b.session.request.return_value = response({'success': True})
        self.b.process_command('fixture_a', 'TEMP', '55')
        self.assertEqual(self.b.config['devices']['fixture_a']['last_setpoint'], 55)
        self.assertIn('fixture_a', self.b.pending_commands)
        self.assertFalse(self.publications('/STATUS'))
        self.assertGreater(self.b.pending_commands['fixture_a'], bridge.time.time() + 19)
        self.assertEqual(self.b.session.request.call_count, 1)

    def test_invalid_commands_do_not_reach_cloud(self):
        for payload in ('nan', 'inf', '-inf', '19', '76', '75.5', '19.5', 'garbage'):
            self.b.process_command('fixture_a', 'TEMP', payload)
        self.b.process_command('fixture_a', 'MODE', 'unsupported')
        self.b.session.request.assert_not_called()
        self.assertFalse(self.publications('/availability'))
        self.assertIn('fixture_a', self.b.pending_commands)

    def test_half_degree_steps_move_setpoint_in_pressed_direction(self):
        self.b.session.request.return_value = response({'success': True})
        # last_setpoint starts at 60: the dialog's +0.5 and -0.5 taps.
        for payload, expected in (('60.5', 61), ('60.5', 60), ('59.5', 59), ('62.0', 62)):
            self.b.process_command('fixture_a', 'TEMP', payload)
            self.assertEqual(self.b.session.request.call_args.kwargs['json'], {'T_SetPoint': expected})
            self.assertEqual(self.b.config['devices']['fixture_a']['last_setpoint'], expected)
        # With no known setpoint a half step rounds up.
        self.b.process_command('fixture_b', 'TEMP', '50.5')
        self.assertEqual(self.b.session.request.call_args.kwargs['json'], {'T_SetPoint': 51})

    def test_mqtt_callback_queues_without_cloud_io_and_rejects_retained(self):
        msg = SimpleNamespace(topic='P/fixture_a/CMD/TEMP', payload=b'55', retain=True)
        self.b.on_mqtt_message(None, None, msg)
        self.assertTrue(self.b.commands.empty())
        msg.retain = False
        self.b.on_mqtt_message(None, None, msg)
        self.assertEqual(self.b.commands.get_nowait(), ('fixture_a', 'TEMP', '55'))
        self.b.session.request.assert_not_called()

    def test_reconnect_resubscribes_and_requires_fresh_status(self):
        self.b.on_connect(self.b.mqtt_client, None, None, 0, None)
        self.assertEqual(self.b.mqtt_client.subscribe.call_count, 2)
        self.assertEqual(self.publications('/availability')[-1].args[1], 'offline')

    def test_discovery_keeps_identity_and_templates_compile(self):
        self.b.publish_discovery('fixture_a', 'Fixture A')
        configs = {c.args[0]: json.loads(c.args[1]) for c in self.publications('/config') if c.args[1]}
        heater = configs['homeassistant/water_heater/fixture_a/config']
        self.assertEqual(heater['unique_id'], 'thermowatt_fixture_a_v314')
        self.assertFalse(heater['optimistic'])
        self.assertEqual(heater['availability_mode'], 'all')
        env = jinja2.Environment()
        for config in configs.values():
            for key, value in config.items():
                if key.endswith('template'):
                    env.from_string(value)
        measured = env.from_string(heater['current_temperature_template'])
        target = env.from_string(heater['temperature_state_template'])
        self.assertEqual(measured.render(value_json=self.valid()), '43.3')
        self.assertEqual(target.render(value_json=self.valid()), '60.0')

    def test_config_exposes_poll_interval(self):
        config = yaml.safe_load((ROOT / 'thermowatt-heater/config.yaml').read_text())
        self.assertEqual(config['options']['poll_interval'], 300)
        self.assertEqual(config['schema']['poll_interval'], 'int(60,3600)')

    def test_app_changelog_covers_current_version_with_short_release_notes(self):
        config = yaml.safe_load((ROOT / 'thermowatt-heater/config.yaml').read_text())
        changelog = (ROOT / 'thermowatt-heater/CHANGELOG.md').read_text(encoding='utf-8')
        sections = re.split(r'^## ', changelog, flags=re.MULTILINE)[1:]
        self.assertTrue(sections, 'App-folder changelog must contain release notes')
        self.assertEqual(sections[0].splitlines()[0].strip(), config['version'])
        for section in sections:
            with self.subTest(version=section.splitlines()[0]):
                bullets = re.findall(r'^- .+', section, flags=re.MULTILINE)
                self.assertGreaterEqual(len(bullets), 1)
                self.assertLessEqual(len(bullets), 5)

    def test_sanitation_cycle_is_independent_of_mode_and_heating(self):
        self.b.publish_discovery('fixture_a', 'Fixture A')
        configs = {c.args[0]: json.loads(c.args[1]) for c in self.publications('/config') if c.args[1]}
        cycle = configs['homeassistant/binary_sensor/fixture_a_legionella/config']
        self.assertEqual(cycle['unique_id'], 'thermowatt_fixture_a_legionella')
        env = jinja2.Environment()
        cycle_template = env.from_string(cycle['value_template'])
        mode_template = env.from_string(configs['homeassistant/water_heater/fixture_a/config']['mode_state_template'])
        # Synthetic protocol cases: idle, active cycle, then heating without a cycle.
        for status, temperature, desired, active, heating in (
            ('32', '40', '45', False, False),
            ('41', '50', '70', True, True),
            ('41', '60', '70', True, True),
            ('33', '65', '70', False, True),
        ):
            with self.subTest(status=status, temperature=temperature):
                body = self.valid()
                body['result'].update(Cmd='17', WaterHeaterSts=status,
                                      T_Avg=temperature, T_dsrd=desired)
                self.b.session.request.return_value = response(body)
                self.assertTrue(self.b.poll_status('fixture_a'))
                published = json.loads(self.publications('/STATUS')[-1].args[1])
                self.assertIs(published['result']['anti_legionella_active'], active)
                self.assertIs(published['result']['heating'], heating)
                self.assertEqual(cycle_template.render(value_json=published), cycle['payload_on'] if active else cycle['payload_off'])
                self.assertEqual(mode_template.render(value_json=published), 'Auto')
        # A pre-upgrade retained payload has no decoded field: stay unknown.
        self.assertEqual(cycle_template.render(value_json=self.valid()), 'None')

    def test_sanitation_flag_ignores_command_and_unrelated_status_bits(self):
        for status, active, heating in ((0, False, False), (1, False, True),
                                        (8, True, False), (9, True, True),
                                        (96, False, False), (97, False, True),
                                        (105, True, True)):
            for cmd in ('9', '17'):
                with self.subTest(status=status, cmd=cmd):
                    body = self.valid()
                    body['result'].update(WaterHeaterSts=str(status), Cmd=cmd)
                    self.b.session.request.return_value = response(body)
                    self.assertTrue(self.b.poll_status('fixture_a'))
                    published = json.loads(self.publications('/STATUS')[-1].args[1])['result']
                    self.assertIs(published['anti_legionella_active'], active)
                    self.assertIs(published['heating'], heating)

    def test_invalid_status_flag_does_not_publish_a_false_cycle_state(self):
        for invalid in (None, True, 'nan', 'bad'):
            with self.subTest(invalid=invalid):
                body = self.valid()
                body['result']['WaterHeaterSts'] = invalid
                self.b.session.request.return_value = response(body)
                self.assertFalse(self.b.poll_status('fixture_a'))
                self.assertFalse(self.publications('/STATUS'))
                self.assertEqual(self.publications('/availability')[-1].args[1], 'offline')

    def fault_status(self, nv='2', volatile='0', firmware='07.00.09.06'):
        body = self.valid()
        body['result'].update(NonVolatileErrors=nv, VolatileErrors=volatile,
                              Tmec_SW_Version=firmware, Cmd='8', WaterHeaterSts='32')
        return body

    def test_ambient_pause_publishes_explanation_without_changing_mode_or_raw_flags(self):
        self.b.session.request.return_value = response(self.fault_status())
        self.assertTrue(self.b.poll_status('fixture_a'))
        result = json.loads(self.publications('/STATUS')[-1].args[1])['result']
        self.assertEqual(result['device_error_status'], 'high_ambient_temperature_pause')
        self.assertTrue(result['high_ambient_temperature_pause'])
        self.assertEqual(result['device_error_mapping'], 'observed_firmware')
        self.assertEqual(result['NonVolatileErrors'], '2')
        self.assertEqual(result['Cmd'], '8')
        self.assertFalse(result['heating'])
        self.assertIn('resume automatically', result['device_error_message'])
        self.assertEqual(self.b.session.request.call_count, 1)
        self.assertEqual(self.b.session.request.call_args.args[0], 'GET')

    def test_ambient_pause_and_clear_logged_once_per_transition_and_per_device(self):
        with self.assertLogs(bridge.LOGGER, level='INFO') as logs:
            self.b.session.request.return_value = response(self.fault_status())
            self.b.poll_status('fixture_a')
            self.b.poll_status('fixture_a')
            self.b.poll_status('fixture_b')
            self.b.session.request.return_value = response(self.fault_status(nv='0'))
            self.b.poll_status('fixture_a')
            self.b.poll_status('fixture_a')
        lines = [line for line in logs.output if '[DEVICE]' in line]
        self.assertEqual(len(lines), 3)
        self.assertIn('device error flags cleared', lines[-1])

    def test_unknown_firmware_does_not_label_error_two_as_ambient_pause(self):
        decoded = bridge.device_error_diagnostics(self.fault_status(firmware='99.00')['result'])
        self.assertEqual(decoded['device_error_status'], 'unmapped_device_error')
        self.assertIsNone(decoded['high_ambient_temperature_pause'])
        self.assertEqual(decoded['unmapped_non_volatile_errors'], 2)

    def test_unknown_bits_are_preserved_even_with_known_ambient_pause(self):
        decoded = bridge.device_error_diagnostics(self.fault_status(nv='6', volatile='8')['result'])
        self.assertEqual(decoded['device_error_status'], 'unmapped_device_error')
        self.assertTrue(decoded['high_ambient_temperature_pause'])
        self.assertEqual(decoded['unmapped_non_volatile_errors'], 4)
        self.assertEqual(decoded['unmapped_volatile_errors'], 8)

    def test_volatile_error_two_is_not_the_observed_nonvolatile_pause_bit(self):
        decoded = bridge.device_error_diagnostics(self.fault_status(nv='0', volatile='2')['result'])
        self.assertEqual(decoded['device_error_status'], 'unmapped_device_error')
        self.assertFalse(decoded['high_ambient_temperature_pause'])

    def test_missing_or_invalid_error_flags_do_not_claim_healthy(self):
        for bad in (None, True, -1, 'nan', '2.0', 2.5, {}, '٢'):
            with self.subTest(bad=bad):
                decoded = bridge.device_error_diagnostics(self.fault_status(nv=bad)['result'])
                self.assertEqual(decoded['device_error_status'], 'unknown_error_status')
        self.assertEqual(bridge.device_error_diagnostics({})['device_error_status'], 'unknown_error_status')

    def test_clear_error_status_is_not_a_claim_of_heating(self):
        decoded = bridge.device_error_diagnostics(self.fault_status(nv='0')['result'])
        self.assertEqual(decoded['device_error_status'], 'ok')
        self.assertFalse(decoded['high_ambient_temperature_pause'])

    def test_error_diagnostics_discovery_uses_existing_status_topic(self):
        self.b.publish_discovery('fixture_a', 'Fixture A')
        configs = [json.loads(c.args[1]) for c in self.publications('/config') if c.args[1]]
        for suffix in ('device_error_status', 'device_error_message'):
            config = next(c for c in configs if c['unique_id'].endswith(suffix))
            self.assertEqual(config['state_topic'], 'P/fixture_a/STATUS')
            self.assertEqual(config['entity_category'], 'diagnostic')
            self.assertEqual(config['availability_mode'], 'all')
        self.b.session.request.assert_not_called()

    def test_saved_cooldown_publishes_heartbeat_and_retry_without_cloud_io(self):
        self.b.config['blocked_until'] = bridge.time.time() + 3600
        self.b.publish_bridge_health(force=True)
        first = json.loads(self.publications('/health')[-1].args[1])
        self.assertEqual(first['state'], 'paused')
        self.assertIsNotNone(first['next_retry'])
        self.assertEqual(first['reason'], 'saved_cloud_cooldown')
        self.assertGreater(first['remaining_seconds'], 3590)
        with patch.object(bridge.time, 'time', return_value=bridge.time.time()+61):
            self.b.publish_bridge_health()
        latest = json.loads(self.publications('/health')[-1].args[1])
        self.assertNotEqual(first['heartbeat'], latest['heartbeat'])
        self.b.session.request.assert_not_called()
        self.b.session.post.assert_not_called()

    def test_diagnostics_are_available_independently_of_cloud_availability(self):
        self.b.publish_bridge_discovery()
        configs = [json.loads(c.args[1]) for c in self.publications('/config') if c.args[1]]
        self.assertEqual(len(configs), 4)
        for config in configs:
            self.assertNotIn('P/fixture_a/availability', json.dumps(config))
            self.assertEqual(config['entity_category'], 'diagnostic')
        retry = next(c for c in configs if c['unique_id'].endswith('next_retry'))
        self.assertEqual(retry['availability_mode'], 'all')

    def test_heartbeat_is_throttled_and_running_has_no_retry_date(self):
        self.b.phase = 'running'
        self.b.publish_bridge_health(force=True)
        self.b.publish_bridge_health()
        self.assertEqual(len(self.publications('/health')), 1)
        health = json.loads(self.publications('/health')[0].args[1])
        self.assertEqual(health['state'], 'running')
        self.assertIsNone(health['next_retry'])

    def test_main_loop_discovers_arbitrary_device_counts_without_extra_logins(self):
        for count in (1, 3, 5):
            with self.subTest(device_count=count):
                self.b.login = MagicMock()
                self.b.mqtt_client.reset_mock()
                self.b.session.request.reset_mock()
                devices = [{'seriale': f'fixture_{index}', 'nome': f'Fixture {index}'}
                           for index in range(count)]
                self.b.session.request.side_effect = [
                    response({'success': True, 'result': {'termostati': devices}}),
                    *[response(self.valid()) for _ in devices],
                ]
                with patch.object(bridge, 'EMAIL', 'test'), patch.object(bridge, 'PASSWORD', 'test'), \
                     patch.object(bridge.time, 'sleep', side_effect=KeyboardInterrupt):
                    self.b.run()
                self.b.login.assert_called_once()
                self.assertEqual(self.b.session.request.call_count, count + 1)
                self.assertEqual(len(self.publications('/STATUS')), count)
                self.assertEqual(set(self.b.config['devices']),
                                 {device['seriale'] for device in devices})

    # ── 1.3.7 regressions ──────────────────────────────────────────────────

    @staticmethod
    def jwt(exp):
        import base64
        encode = lambda data: base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip('=')
        return f"{encode({'alg': 'none'})}.{encode({'exp': exp})}.sig"

    def test_token_expiry_reads_exp_and_rejects_garbage(self):
        self.assertEqual(bridge.token_expiry(self.jwt(1234)), 1234.0)
        for bad in (None, '', 'opaque-token', 'a.b.c', self.jwt('soon'), self.jwt(True)):
            with self.subTest(bad=bad):
                self.assertIsNone(bridge.token_expiry(bad))

    def test_token_refreshed_before_expiry_without_a_401(self):
        self.b.config.update(access_token=self.jwt(bridge.time.time() + 30), refresh_token='r')
        self.b.session.post.return_value = response({'result': {
            'accessToken': self.jwt(bridge.time.time() + 1800), 'refreshToken': 'r2'}})
        self.b.session.request.return_value = response(self.valid())
        with self.assertLogs(bridge.LOGGER, level='INFO') as logs:
            self.assertTrue(self.b.poll_status('fixture_a'))
        self.assertEqual(self.b.session.post.call_count, 1)
        self.assertEqual(self.b.session.request.call_count, 1)
        self.assertFalse([line for line in logs.output if line.startswith('WARNING') and '[HTTP]' in line])

    def test_valid_token_is_not_refreshed_early(self):
        self.b.config.update(access_token=self.jwt(bridge.time.time() + 1800), refresh_token='r')
        self.b.session.request.return_value = response(self.valid())
        self.assertTrue(self.b.poll_status('fixture_a'))
        self.b.session.post.assert_not_called()

    def test_expected_401_with_successful_refresh_is_not_a_warning(self):
        self.b.session.request.side_effect = [response({}, 401), response(self.valid())]
        self.b.session.post.return_value = response({'result': {
            'accessToken': 'opaque', 'refreshToken': 'r2'}})
        self.b.config['refresh_token'] = 'r'
        with self.assertLogs(bridge.LOGGER, level='INFO') as logs:
            self.assertTrue(self.b.poll_status('fixture_a'))
        self.assertIn('status=401', '\n'.join(logs.output))
        self.assertIn('access token expired; refreshing', '\n'.join(logs.output))
        self.assertFalse([line for line in logs.output if line.startswith('WARNING') and '[HTTP]' in line])

    def test_next_retry_template_never_renders_empty_string(self):
        self.b.publish_bridge_discovery()
        retry = next(json.loads(c.args[1]) for c in self.publications('/config')
                     if 'next_retry' in c.args[0])
        template = jinja2.Environment().from_string(retry['value_template'])
        self.assertEqual(template.render(value_json={'next_retry': None}), 'None')
        stamp = '2026-01-01T00:00:00+00:00'
        self.assertEqual(template.render(value_json={'next_retry': stamp}), stamp)

    def test_protective_pause_command_shows_manual_and_paused(self):
        self.b.publish_discovery('fixture_a', 'Fixture A')
        configs = {c.args[0]: json.loads(c.args[1]) for c in self.publications('/config') if c.args[1]}
        env = jinja2.Environment()
        mode = env.from_string(configs['homeassistant/water_heater/fixture_a/config']['mode_state_template'])
        paused = configs['homeassistant/binary_sensor/fixture_a_heating_paused/config']
        paused_template = env.from_string(paused['value_template'])
        for cmd, expected_mode, is_paused in (('8', 'Manual', True), ('9', 'Manual', False),
                                              ('16', 'Off', False), ('17', 'Auto', False)):
            with self.subTest(cmd=cmd):
                body = self.valid()
                body['result']['Cmd'] = cmd
                self.b.session.request.return_value = response(body)
                self.assertTrue(self.b.poll_status('fixture_a'))
                published = json.loads(self.publications('/STATUS')[-1].args[1])
                self.assertEqual(published['result']['Cmd'], cmd)
                self.assertEqual(mode.render(value_json=published), expected_mode)
                self.assertIs(published['result']['heating_paused'], is_paused)
                self.assertEqual(paused_template.render(value_json=published),
                                 paused['payload_on'] if is_paused else paused['payload_off'])
        self.assertEqual(paused_template.render(value_json=self.valid()), 'None')

    def status_with(self, temperature, flags):
        body = self.valid()
        body['result'].update(T_Avg=temperature, WaterHeaterSts=str(flags))
        self.b.session.request.return_value = response(body)
        self.assertTrue(self.b.poll_status('fixture_a'))
        return json.loads(self.publications('/STATUS')[-1].args[1])

    def test_unsettled_reading_holds_last_stable_temperature_and_keeps_raw(self):
        self.b.publish_discovery('fixture_a', 'Fixture A')
        heater = json.loads(self.publications('/water_heater/fixture_a/config')[-1].args[1])
        current = jinja2.Environment().from_string(heater['current_temperature_template'])
        with patch.object(bridge.time, 'monotonic', return_value=1000):
            stable = self.status_with('45', 33)
        self.assertEqual(current.render(value_json=stable), '45.0')
        self.assertFalse(stable['result']['temperature_unsettled'])
        with patch.object(bridge.time, 'monotonic', return_value=1300):
            dip = self.status_with('25', 97)
        self.assertEqual(dip['result']['T_Avg'], '25')
        self.assertTrue(dip['result']['temperature_unsettled'])
        self.assertEqual(current.render(value_json=dip), '45.0')
        with patch.object(bridge.time, 'monotonic', return_value=1600):
            recovered = self.status_with('39', 33)
        self.assertEqual(current.render(value_json=recovered), '39.0')
        # Pre-upgrade retained payloads still render the raw reading.
        self.assertEqual(current.render(value_json=self.valid()), '43.3')

    def test_unsettled_hold_expires_and_needs_a_prior_stable_reading(self):
        with patch.object(bridge.time, 'monotonic', return_value=0):
            self.assertEqual(self.status_with('25', 96)['result']['T_Avg_settled'], '25')
            self.status_with('50', 32)
        with patch.object(bridge.time, 'monotonic', return_value=bridge.MyThermowattBridge.SETTLED_HOLD_SECONDS + 1):
            self.assertEqual(self.status_with('30', 96)['result']['T_Avg_settled'], '30')

    def test_legacy_and_stub_discovery_topics_are_cleared_not_published(self):
        self.b.publish_discovery('fixture_a', 'Fixture A')
        calls = self.b.mqtt_client.publish.call_args_list
        cleared = {c.args[0] for c in calls if c.args[1] == ''}
        self.assertEqual(cleared, {
            'homeassistant/binary_sensor/fixture_a/heating/config',
            'homeassistant/sensor/fixture_a_energy_today/config',
            'homeassistant/sensor/fixture_a_energy_month/config',
            'homeassistant/sensor/fixture_a_energy_total/config',
        })
        for call in calls:
            if call.args[0] in cleared:
                self.assertTrue(call.kwargs.get('retain'))
        published = [c.args[0] for c in calls if c.args[1] != '']
        self.assertFalse([t for t in published if 'energy' in t])
        self.assertFalse([json.loads(c.args[1]) for c in calls
                          if c.args[1] and 'state_topic' in json.loads(c.args[1])
                          and json.loads(c.args[1])['state_topic'].endswith('/ENERGY')])

    def test_main_loop_quota_error_stops_remaining_device_requests(self):
        self.b.login = MagicMock()
        self.b.session.request.side_effect = [
            response({'success': True, 'result': {'termostati': [
                {'seriale': 'fixture_a'}, {'seriale': 'fixture_b'}]}}),
            response({'success': False, 'error': 'Daily request limit exceeded'}),
        ]
        with patch.object(bridge, 'EMAIL', 'test'), patch.object(bridge, 'PASSWORD', 'test'), \
             patch.object(bridge.time, 'sleep', side_effect=KeyboardInterrupt):
            self.b.run()
        self.assertEqual(self.b.session.request.call_count, 2)
        self.assertFalse(self.publications('/STATUS'))


if __name__ == '__main__':
    unittest.fixture_a()

