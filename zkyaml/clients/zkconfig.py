import os
import yaml
import logging
import threading
import logging.config
from kazoo.client import KazooClient
import retrying as retrying
from zkyaml.common import logger

# The libyaml-backed loader builds the same objects as FullLoader; PyYAML only has it when built with libyaml.
CONFIG_YAML_LOADER = getattr(yaml, 'CFullLoader', yaml.FullLoader)
# Seconds a forked child waits for its own Zookeeper session before it keeps the config it inherited.
CHILD_CONNECT_TIMEOUT = 5


class AutoUpdatedConfig:
    def __init__(self,data,central_config):
        self._data = data
        self._central_config = central_config
        self._need_to_update = False

    def notify(self, *args, **kwargs):
        self._need_to_update = True

    def check_update(self):
        try:
            self._central_config.ensure_watching_in_this_process()
            if self._need_to_update or self._data is None:
                if self.update(self._central_config._get_config_dict()):
                    self._need_to_update = False
        except:
            pass

    def update(self, config):
        if isinstance(config, AutoUpdatedConfig):
            config = config._data
        if not isinstance(config, dict):
            return False
        if self._data is None:
            self._data = dict(config)
        else:
            self._data.update(config)
        return True

    def get(self, key, default=None):
        self.check_update()
        return self._data.get(key,default)

    def __getitem__(self, item):
        self.check_update()
        return self._data[item]

    def __contains__(self, item):
        self.check_update()
        return item in self._data

    def get_data(self):
        self.check_update()
        return self._data

    def __repr__(self):
        return self._data.__repr()

    def __str__(self):
        return self._data.__str__()


class ZookeeperDataWatcher:
    def __init__(self, path, centeral_config):
        self._centeral_config = centeral_config
        self._path = path
        
    def __call__(self, *args, **kwargs):
        result = True
        try:
            event = args[2]
            if event:
                if event.type == 'DELETED':
                    result =  False
                elif event.type == 'CHANGED':
                    result =  True
                self._centeral_config._handle_watch(*args, **kwargs)
        except:
            logging.exception('ZookeeperDataWatcher failed')
        return result


class ZKUtils:
    @staticmethod
    def resolve_diff(old_data,new_data):
        diff_dict = {}
        for k,v in new_data.items():
            if k not in old_data or v != old_data[k]:
                diff_dict[k] = v
        for k,v in old_data.items():
            if k not in new_data:
                diff_dict[k] = v

        return diff_dict


class ZKConfig:
    def __init__(self, hosts, context_list, watch=True):
        """
        :param hosts: Zookeeper hosts
        :param context_list: list of contexts, In case of multy context the context with the higher index
               will override lower index context
        :param watch: When watch is enabled all config instances will be updates when zookeeper is updated
        """

        self._hosts = hosts
        self._context_list = context_list
        self._pid = os.getpid()
        self._watching = watch
        self._config = None
        self._observers = []
        self._fetch_config_lock = threading.RLock()

        # Start zookeeper.
        self._zk = KazooClient(self._hosts)
        self._zk.start()

        # Fetch config for the first time; retry to ride out transient ZK blips
        # and fail fast instead of running with no config.
        try:
            self._fetch_config_with_retry()
        except:
            self._zk.stop()
            raise

        self._data_watchers = {}
        self._watch_callback_runinng = False
        self._update_on_watch = False
        self._fetch_config = False

        if watch:
            self._watch()
        else:
            self._zk.stop()

    def _watch(self):
        self._update_on_watch = False
        for c in self._context_list:
            self._zk.ensure_path(c)
        for c in self._context_list:
            self._data_watchers[c] = self._zk.DataWatch(c, ZookeeperDataWatcher(c, self))
        self._update_on_watch = True

    def ensure_watching_in_this_process(self):
        """
        A forked child inherits the parent's config but not its kazoo threads, so it would never see
        another update. On its first config read the child opens its own session and watches and
        re-fetches. If Zookeeper is unreachable it keeps the inherited config and does not retry.
        """
        if self._pid == os.getpid() or not self._watching:
            return
        self._pid = os.getpid()
        # A parent thread may have held the lock at fork time; that thread does not exist here.
        self._fetch_config_lock = threading.RLock()
        # The inherited client is left untouched: its threads are gone and its socket is the parent's session.
        zk = KazooClient(self._hosts)
        try:
            zk.start(timeout=CHILD_CONNECT_TIMEOUT)
            self._zk = zk
            self._watch()
            self._fetch_config = True
            self.fetch_config()
        except Exception:
            logger.exception('Zookeeper: forked process %s keeps its inherited config' % self._pid)
            zk.stop()

    def _handle_watch(self, *args, **kwargs):
        if self._update_on_watch:
            self._fetch_config = True
            self.fetch_config()

    def fetch_config(self):
        try:
            with self._fetch_config_lock:
                if self._fetch_config:
                    old_data = self._config
                    self._get_config()
                    print(('Zookeeper: Config Updated: %s' % str(ZKUtils.resolve_diff(old_data,self._config))))
                    self._fetch_config = False

        except Exception as e:
            print(('Zookeeper: Error Fetching Config Thread: %s'% e))

    def get_config(self):
        self.ensure_watching_in_this_process()
        if self._config is None:
            self._fetch_config_with_retry()
        auto_updated_config = AutoUpdatedConfig(self._config,self)
        self._observers.append(auto_updated_config)
        return auto_updated_config

    @retrying.retry(stop_max_attempt_number=3, wait_fixed=2000, retry_on_exception=lambda e: True)
    def _fetch_config_with_retry(self):
        with self._fetch_config_lock:
            if self._config is None:
                self._get_config()

    def _get_config_dict(self):
        return self._config

    def _get_config(self):
        """
        load config from zookeeper
        On failure keeps the last known good config; raises only when there is
        no previous config to fall back to.
        :return: dict
        """
        try:
            zk = self._zk
            global_config = {}
            for cr in self._context_list:
                context_config_yaml, s = zk.get(cr)
                context_config = yaml.load(context_config_yaml, Loader=CONFIG_YAML_LOADER)
                if context_config:
                    global_config.update(context_config)
            if not global_config:
                raise ValueError('Fetched empty config from %s' % self._context_list)
            # context config overrides the global config
            self._config = global_config
            for obserever in self._observers:
                obserever.notify(self._config)
            logger.info('Zookeeper Config Fetched from %s' % self._context_list)
        except:
            logger.exception('Zookeeper failed!')
            if self._config is None:
                raise
