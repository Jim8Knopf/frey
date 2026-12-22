"""The Jinja in configure/indexers.yml that decides whether a credentialled
indexer may be added, and what field list Prowlarr is sent.

These are expressions inside tasks rather than a template, so nothing renders
them until a deploy reaches a live Prowlarr - and a wrong field list fails
SILENTLY, exactly the way the Traefik labels did. The expressions are pinned
here instead, read out of the task file so they cannot drift from it.
"""

import pathlib
import re
import unittest

from jinja2 import Environment

TASKS = pathlib.Path(__file__).parents[1] / 'tasks' / 'configure' / 'indexers.yml'


def environment():
    env = Environment()
    # Filters and tests Ansible provides and plain Jinja does not.
    env.filters['dict2items'] = lambda d: [{'key': k, 'value': v} for k, v in d.items()]
    env.tests['truthy'] = bool
    return env


def expression(anchor):
    """Pull a `key: >-` block's Jinja out of the task file by its key name.

    Reading the real file rather than restating the expression is the whole
    point: a test holding its own copy would keep passing after the task was
    changed.
    """
    text = TASKS.read_text()
    match = re.search(rf'^\s*{re.escape(anchor)}: >-\n(.*?)(?=\n\s*\w[\w.]*:|\n\s*-\s|\Z)',
                      text, re.S | re.M)
    if not match:
        raise AssertionError(f'{anchor} not found in {TASKS}')
    body = match.group(1)
    opened = body.count('{{')
    closed = body.count('}}')
    if opened != 1 or closed != 1:
        raise AssertionError(f'{anchor} did not yield one Jinja expression')
    return body


class IndexerCredentialGate(unittest.TestCase):
    """A private tracker must not reach Prowlarr without its credential.

    Added with no session cookie it authenticates as nobody, fails every
    search, and Prowlarr re-stamps disabledTill at failure+24h on each one -
    so it is permanently banned before anyone notices it was never
    configured. That is the same ban-that-never-expires mechanism that killed
    AudioBookBay, arrived at from the opposite direction.
    """

    MAM = {'name': 'MyAnonamouse', 'definition': 'MyAnonamouse', 'audiobooks': True,
           'secret_field': {'name': 'mam_id', 'secret': 'myanonamouse_id'}}
    TPB = {'name': 'The Pirate Bay', 'definition': 'thepiratebay'}
    YTS = {'name': 'YTS', 'definition': 'yts', 'base_url': 'https://web.yts.gg/'}

    def setUp(self):
        self.env = environment()
        self.present_src = expression('media_secrets_present')
        self.unconfigured_src = expression('media_indexers_unconfigured')
        self.fields_src = expression('indexer_fields')

    def render(self, src, **ctx):
        return self.env.from_string(src).render(**ctx)

    def held_back(self, secrets, indexers=None):
        present = self.render(self.present_src, media_secrets=secrets)
        return self.render(
            self.unconfigured_src,
            media_indexers=indexers if indexers is not None else [self.TPB, self.YTS, self.MAM],
            media_secrets_present=eval(present))

    def test_a_missing_credential_holds_the_indexer_back(self):
        self.assertEqual(eval(self.held_back({'prowlarr': 'abc'})), ['MyAnonamouse'])

    def test_an_empty_credential_counts_as_missing(self):
        """The dangerous case: present as a key, useless as a cookie."""
        self.assertEqual(
            eval(self.held_back({'prowlarr': 'abc', 'myanonamouse_id': ''})),
            ['MyAnonamouse'])

    def test_a_present_credential_releases_the_indexer(self):
        self.assertEqual(
            eval(self.held_back({'prowlarr': 'abc', 'myanonamouse_id': 'cookie'})), [])

    def test_indexers_needing_no_credential_are_never_held_back(self):
        self.assertEqual(eval(self.held_back({}, indexers=[self.TPB, self.YTS])), [])


class IndexerFieldList(unittest.TestCase):
    """What Prowlarr is actually POSTed. Prowlarr rejects a duplicated field,
    and silently keeps a stale default for one that was never replaced."""

    MAM = IndexerCredentialGate.MAM
    TPB = IndexerCredentialGate.TPB
    YTS = IndexerCredentialGate.YTS

    def setUp(self):
        self.env = environment()
        self.fields_src = expression('indexer_fields')

    def fields(self, definition, item, secrets):
        return eval(self.env.from_string(self.fields_src).render(
            definition=definition, item=item, media_secrets=secrets))

    def test_the_credential_replaces_the_definitions_empty_one_exactly_once(self):
        definition = {'fields': [{'name': 'baseUrl', 'value': 'https://www.myanonamouse.net/'},
                                 {'name': 'mam_id', 'value': ''},
                                 {'name': 'minimumSeeders', 'value': 1}]}
        fields = self.fields(definition, self.MAM, {'myanonamouse_id': 'cookie'})
        names = [f['name'] for f in fields]
        self.assertEqual(names.count('mam_id'), 1)
        self.assertEqual(dict((f['name'], f['value']) for f in fields)['mam_id'], 'cookie')

    def test_a_definitions_base_url_survives_when_nothing_overrides_it(self):
        """The regression this nearly shipped: rejecting baseUrl unconditionally
        strips the default that most indexers rely on."""
        definition = {'fields': [{'name': 'baseUrl', 'value': 'https://www.myanonamouse.net/'},
                                 {'name': 'mam_id', 'value': ''}]}
        fields = self.fields(definition, self.MAM, {'myanonamouse_id': 'cookie'})
        self.assertEqual(dict((f['name'], f['value']) for f in fields)['baseUrl'],
                         'https://www.myanonamouse.net/')

    def test_an_explicit_base_url_replaces_it_exactly_once(self):
        definition = {'fields': [{'name': 'baseUrl', 'value': 'https://yts.mx/'},
                                 {'name': 'minimumSeeders', 'value': 1}]}
        fields = self.fields(definition, self.YTS, {})
        names = [f['name'] for f in fields]
        self.assertEqual(names.count('baseUrl'), 1)
        self.assertEqual(dict((f['name'], f['value']) for f in fields)['baseUrl'],
                         'https://web.yts.gg/')

    def test_an_ordinary_indexer_is_passed_through_untouched(self):
        definition = {'fields': [{'name': 'baseUrl', 'value': 'https://thepiratebay.org/'},
                                 {'name': 'minimumSeeders', 'value': 1}]}
        self.assertEqual(self.fields(definition, self.TPB, {}), definition['fields'])

    def test_a_definition_with_no_fields_does_not_explode(self):
        self.assertEqual(self.fields({}, self.TPB, {}), [])


if __name__ == '__main__':
    unittest.main()
