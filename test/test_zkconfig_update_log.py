import contextlib
import io
import unittest.mock as mock
from unittest import TestCase

import yaml

import zkyaml.clients.zkconfig as zkconfig
from zkyaml.common import logger

CONTEXT = '/vc_yaml/staging'
SECRET = 'secret-token-value'


class TestZKConfigUpdateLog(TestCase):
    """ZKConfig against a mocked KazooClient: config values must never reach the logs."""

    def setUp(self):
        self._znodes = {CONTEXT: yaml.dump({'a': 1})}
        zk = mock.MagicMock()
        zk.get.side_effect = lambda path: (self._znodes[path].encode(), None)
        patcher = mock.patch.object(zkconfig, 'KazooClient', return_value=zk)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _capture(self, action):
        stdout = io.StringIO()
        with self.assertLogs(logger, level='DEBUG') as logs, contextlib.redirect_stdout(stdout):
            action()
        return logs.output, stdout.getvalue()

    """
    GIVEN a ZKConfig with no config loaded yet
    WHEN  it is created and fetches the config for the first time
    THEN  exactly one line names the contexts fetched, and nothing is printed
    """
    def test_initial_load_logs_contexts_once(self):
        logs, stdout = self._capture(lambda: zkconfig.ZKConfig('zk', [CONTEXT], watch=True))

        self.assertEqual(logs, ["INFO:zkyaml:Zookeeper Config Fetched from ['%s']" % CONTEXT])
        self.assertEqual(stdout, '')

    """
    GIVEN a watching ZKConfig whose znode changes to hold a secret value
    WHEN  the ZooKeeper watch fires
    THEN  the new config is applied and a single line says so, without any config data
    """
    def test_watch_update_logs_one_line_without_data(self):
        client = zkconfig.ZKConfig('zk', [CONTEXT], watch=True)
        self._znodes[CONTEXT] = yaml.dump({'a': 2, 'token': SECRET})

        logs, stdout = self._capture(client._handle_watch)

        self.assertEqual(client.get_config()['token'], SECRET)
        self.assertEqual(logs, ['INFO:zkyaml:Zookeeper: dynamic config updated'])
        self.assertEqual(stdout, '')
