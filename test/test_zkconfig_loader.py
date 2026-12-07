import datetime
import importlib
from unittest import TestCase, mock

import yaml

import zkyaml.clients.zkconfig as zkconfig

CONTEXT_CONFIG = {
    'service': {'rate_limit': {'rps': 10, 'burst': 1.5}, 'enabled': True, 'hosts': ['a:1', 'b:2'], 'token': None},
    'nested': [{'name': 'x', 'weights': [0.1, 2, -3]}, {'name': 'y', 'empty': {}, 'empty_list': []}],
    'strings': {'multiline': 'line one\nline two\n', 'unicode': 'שלום', 'looks_like_int': '007', 'quoted': 'yes'},
    'when': datetime.date(2026, 12, 7),
    'pair': (1, 'two'),
    'big': 2 ** 70,
}


class FakeKazooClient:
    def __init__(self, hosts, nodes):
        self._nodes = nodes

    def start(self):
        pass

    def stop(self):
        pass

    def get(self, path):
        return self._nodes[path], None


def load_config(nodes):
    with mock.patch.object(zkconfig, 'KazooClient', lambda hosts: FakeKazooClient(hosts, nodes)):
        return zkconfig.ZKConfig('fake:2181', sorted(nodes), watch=False).get_config().get_data()


class TestConfigYamlLoader(TestCase):
    """
    GIVEN a context node written the way UpdateConfigService writes it (yaml.dump of a dict)
    WHEN  ZKConfig fetches it
    THEN  the config equals what FullLoader builds from the same bytes, types included
    """
    def test_same_config_as_full_loader(self):
        raw = yaml.dump(CONTEXT_CONFIG).encode()
        config = load_config({'/vc_yaml/global': raw})
        expected = yaml.load(raw, Loader=yaml.FullLoader)
        self.assertEqual(config, expected)
        self.assertEqual(repr(config), repr(expected))
        self.assertEqual(config['pair'], (1, 'two'))

    """
    GIVEN PyYAML with libyaml
    WHEN  zkconfig is imported
    THEN  it parses with the libyaml loader
    """
    def test_uses_libyaml_loader_when_available(self):
        if not yaml.__with_libyaml__:
            self.skipTest('PyYAML built without libyaml')
        self.assertIs(zkconfig.CONFIG_YAML_LOADER, yaml.CFullLoader)

    """
    GIVEN PyYAML without libyaml (no CFullLoader attribute)
    WHEN  zkconfig is imported and fetches config
    THEN  it falls back to FullLoader instead of failing to load config
    """
    def test_falls_back_without_libyaml(self):
        try:
            with mock.patch.dict(yaml.__dict__):
                yaml.__dict__.pop('CFullLoader', None)
                importlib.reload(zkconfig)
                self.assertIs(zkconfig.CONFIG_YAML_LOADER, yaml.FullLoader)
                config = load_config({'/vc_yaml/global': yaml.dump(CONTEXT_CONFIG).encode()})
                self.assertEqual(config['service']['rate_limit']['rps'], 10)
        finally:
            importlib.reload(zkconfig)
