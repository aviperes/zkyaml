import json
import os
import time
from unittest import TestCase

import yaml
from kazoo.client import KazooClient

import zkyaml.clients.zkconfig as zkconfig

ZK_HOSTS = '127.0.0.1:2181'
GLOBAL = '/zkyaml_fork_test/global'
CONTEXT = '/zkyaml_fork_test/context'


def wait_for(predicate, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


class TestConfigInForkedChild(TestCase):
    def setUp(self):
        self._zk = KazooClient(ZK_HOSTS)
        self._zk.start()
        for path, data in ((GLOBAL, {'from_global': True}), (CONTEXT, {'rps': 10})):
            self._zk.ensure_path(path)
            self._zk.set(path, yaml.dump(data).encode())

    def tearDown(self):
        self._zk.delete('/zkyaml_fork_test', recursive=True)
        self._zk.stop()

    @staticmethod
    def _set_rps(rps):
        # A fresh client, because children cannot use a client created before fork.
        zk = KazooClient(ZK_HOSTS)
        zk.start()
        zk.set(CONTEXT, yaml.dump({'rps': rps}).encode())
        zk.stop()

    def _run_child(self, child, timeout=30.0):
        """Fork, run child() in the child, and return what it wrote to the pipe as JSON."""
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(r)
            try:
                result = child()
            except BaseException as e:
                result = {'error': repr(e)}
            os.write(w, json.dumps(result).encode())
            os._exit(0)
        os.close(w)
        chunks = []
        while True:
            chunk = os.read(r, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        os.close(r)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(status, 0)
        return json.loads(b''.join(chunks))

    """
    GIVEN a watching ZKConfig and a config object created before fork (like a module-level conf)
    WHEN  a long-lived child reads config after the value changes in Zookeeper
    THEN  both the pre-fork config object and a new get_config() return the new value
    """
    def test_child_sees_updates_after_fork(self):
        client = zkconfig.ZKConfig(ZK_HOSTS, [GLOBAL, CONTEXT])
        module_conf = client.get_config()

        def child():
            first = module_conf['rps']
            self._set_rps(1)
            updated = wait_for(lambda: module_conf['rps'] == 1)
            return {'first': first, 'module_conf': module_conf['rps'], 'updated': updated,
                    'get_config': client.get_config()['rps'], 'from_global': module_conf['from_global']}

        result = self._run_child(child)
        self.assertEqual(result, {'first': 10, 'module_conf': 1, 'updated': True, 'get_config': 1,
                                  'from_global': True})

    """
    GIVEN a parent whose config changed in Zookeeper after it forked a child, before the child read config
    WHEN  the child reads config for the first time
    THEN  it gets the current value, not the one it inherited
    """
    def test_child_refetches_on_first_read(self):
        client = zkconfig.ZKConfig(ZK_HOSTS, [GLOBAL, CONTEXT])
        module_conf = client.get_config()

        def child():
            time.sleep(1)  # the parent changes the value meanwhile
            return {'rps': module_conf['rps']}

        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(r)
            os.write(w, json.dumps(child()).encode())
            os._exit(0)
        os.close(w)
        self._set_rps(3)
        result = json.loads(os.read(r, 65536))
        os.close(r)
        os.waitpid(pid, 0)
        self.assertEqual(result, {'rps': 3})

    """
    GIVEN a parent that forked children which opened their own sessions and then exited
    WHEN  the value changes in Zookeeper
    THEN  the parent still receives the update
    """
    def test_parent_keeps_watching_after_children_exit(self):
        client = zkconfig.ZKConfig(ZK_HOSTS, [GLOBAL, CONTEXT])
        module_conf = client.get_config()
        for _ in range(3):
            self.assertEqual(self._run_child(lambda: {'rps': module_conf['rps']}), {'rps': 10})
        self._set_rps(7)
        self.assertTrue(wait_for(lambda: module_conf['rps'] == 7))

    """
    GIVEN a ZKConfig created with watch=False
    WHEN  a forked child reads config
    THEN  the child keeps the inherited config, as before
    """
    def test_unwatched_config_is_left_alone_in_child(self):
        client = zkconfig.ZKConfig(ZK_HOSTS, [GLOBAL, CONTEXT], watch=False)
        conf = client.get_config()

        def child():
            self._set_rps(5)
            return {'rps': conf['rps'], 'same_client': client.get_config()['rps']}

        self.assertEqual(self._run_child(child), {'rps': 10, 'same_client': 10})

    """
    GIVEN a forked child that cannot reach Zookeeper
    WHEN  it reads config
    THEN  it returns the inherited config within the connect timeout instead of failing or hanging
    """
    def test_child_keeps_inherited_config_when_zookeeper_unreachable(self):
        client = zkconfig.ZKConfig(ZK_HOSTS, [GLOBAL, CONTEXT])
        module_conf = client.get_config()

        def child():
            client._hosts = '127.0.0.1:1'
            start = time.time()
            rps = module_conf['rps']
            return {'rps': rps, 'seconds': time.time() - start, 'second_read': module_conf['rps']}

        result = self._run_child(child)
        self.assertEqual((result['rps'], result['second_read']), (10, 10))
        self.assertLess(result['seconds'], zkconfig.CHILD_CONNECT_TIMEOUT + 2)
