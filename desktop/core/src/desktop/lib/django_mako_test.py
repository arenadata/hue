#!/usr/bin/env python
# Licensed to Cloudera, Inc. under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  Cloudera, Inc. licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os
import stat
import time
import shutil
import logging
import tempfile
import threading
from types import SimpleNamespace

import pytest

from desktop.lib import django_mako
from desktop.lib.django_mako import DesktopLookup

THREAD_COUNT = 16


def _run_concurrently(target, count=THREAD_COUNT, timeout=30):
  barrier = threading.Barrier(count)
  results = [None] * count
  errors = [None] * count

  def runner(index):
    try:
      barrier.wait(timeout=timeout)
      results[index] = target()
    except BaseException as error:
      errors[index] = error

  threads = [threading.Thread(target=runner, args=(index,)) for index in range(count)]
  for thread in threads:
    thread.start()

  deadline = time.monotonic() + timeout
  for thread in threads:
    thread.join(timeout=max(0.0, deadline - time.monotonic()))

  assert not [thread for thread in threads if thread.is_alive()], 'worker threads did not finish'
  return results, [error for error in errors if error is not None]


def _redirect_mkdtemp(monkeypatch, tmp_path, delay=0.0):
  created = []
  real_mkdtemp = tempfile.mkdtemp

  def fake_mkdtemp(*args, **kwargs):
    kwargs['dir'] = str(tmp_path)
    path = real_mkdtemp(*args, **kwargs)
    created.append(path)
    if delay:
      time.sleep(delay)
    return path

  monkeypatch.setattr(tempfile, 'mkdtemp', fake_mkdtemp)
  return created


def _stub_atexit(monkeypatch):
  registrations = []
  monkeypatch.setattr(
    django_mako,
    'atexit',
    SimpleNamespace(register=lambda *args, **kwargs: registrations.append((args, kwargs))),
  )
  return registrations


def test_get_loader_creates_one_module_dir_from_concurrent_threads(tmp_path, monkeypatch):
  lookup = DesktopLookup()
  created = _redirect_mkdtemp(monkeypatch, tmp_path, delay=0.02)
  registrations = _stub_atexit(monkeypatch)

  loaders, errors = _run_concurrently(lambda: lookup._get_loader('desktop'))

  assert errors == []
  assert len(created) == 1, created
  assert len(registrations) == 1
  assert registrations[0][0] == (shutil.rmtree, created[0])
  assert registrations[0][1] == {'ignore_errors': True}
  assert len(lookup.loaders) == 1
  assert len({id(loader) for loader in loaders}) == 1
  assert len(os.listdir(tmp_path)) == 1
  assert os.path.basename(created[0]).startswith('%s%d_' % (django_mako.MAKO_DIR_PREFIX, os.getpid()))


def test_module_dir_is_created_lazily(tmp_path, monkeypatch):
  lookup = DesktopLookup()
  created = _redirect_mkdtemp(monkeypatch, tmp_path)
  _stub_atexit(monkeypatch)

  assert lookup.module_dir is None
  assert created == []

  first = lookup._get_module_dir()
  second = lookup._get_module_dir()

  assert first == second
  assert created == [first]
  assert lookup.module_dir == first
  assert os.path.isdir(first)
  assert stat.S_IMODE(os.stat(first).st_mode) & 0o077 == 0


def test_module_dir_creation_failure_is_retryable(tmp_path, monkeypatch):
  lookup = DesktopLookup()
  real_mkdtemp = tempfile.mkdtemp
  attempts = []

  def failing_mkdtemp(*args, **kwargs):
    attempts.append(1)
    if len(attempts) == 1:
      raise OSError('temporary storage is unavailable')
    kwargs['dir'] = str(tmp_path)
    return real_mkdtemp(*args, **kwargs)

  monkeypatch.setattr(tempfile, 'mkdtemp', failing_mkdtemp)
  registrations = _stub_atexit(monkeypatch)

  with pytest.raises(OSError):
    lookup._get_module_dir()

  assert lookup.module_dir is None
  assert registrations == []

  created = lookup._get_module_dir()

  assert len(attempts) == 2
  assert lookup.module_dir == created
  assert len(registrations) == 1
  assert os.path.isdir(created)


def test_loader_construction_failure_releases_lock_and_retries(tmp_path, monkeypatch):
  lookup = DesktopLookup()
  created = _redirect_mkdtemp(monkeypatch, tmp_path)
  _stub_atexit(monkeypatch)
  attempts = []

  class FailingOnceLookup:
    def __init__(self, **kwargs):
      attempts.append(kwargs['module_directory'])
      if len(attempts) == 1:
        raise RuntimeError('loader construction failed')

  monkeypatch.setattr(django_mako, 'TemplateLookup', FailingOnceLookup)

  with pytest.raises(RuntimeError):
    lookup._get_loader('desktop')

  assert lookup.loaders == {}
  assert len(created) == 1

  results = []
  errors = []

  def retry():
    try:
      results.append(lookup._get_loader('desktop'))
    except BaseException as error:
      errors.append(error)

  thread = threading.Thread(target=retry)
  thread.start()
  thread.join(timeout=5)

  assert not thread.is_alive(), 'loader lock was not released'
  assert errors == []
  assert len(results) == 1
  assert lookup.loaders['desktop'] is results[0]
  assert len(attempts) == 2
  assert len(created) == 1


def test_warm_paths_do_not_take_the_lock(tmp_path, monkeypatch):
  lookup = DesktopLookup()
  lookup.module_dir = str(tmp_path)
  loader = object()
  lookup.loaders['desktop'] = loader

  class ExplodingLock:
    def __enter__(self):
      raise AssertionError('the warm path must not take the lock')

    def __exit__(self, *args):
      return False

  monkeypatch.setattr(lookup, '_lock', ExplodingLock())

  assert lookup._get_module_dir() == str(tmp_path)
  assert lookup._get_loader('desktop') is loader


def test_get_template_requires_a_current_app(monkeypatch):
  lookup = DesktopLookup()
  monkeypatch.setattr(django_mako.apputil, 'get_current_app', lambda: None)

  with pytest.raises(Exception, match='no app!'):
    lookup.get_template('login.mako')


def test_get_template_delegates_to_the_app_loader(monkeypatch):
  lookup = DesktopLookup()
  calls = []

  class StubLoader:
    def get_template(self, uri):
      calls.append(uri)
      return 'rendered'

  def get_loader(app):
    calls.append(app)
    return StubLoader()

  monkeypatch.setattr(django_mako.apputil, 'get_current_app', lambda: 'desktop')
  monkeypatch.setattr(lookup, '_get_loader', get_loader)

  assert lookup.get_template('login.mako') == 'rendered'
  assert calls == ['desktop', 'login.mako']


def test_each_app_gets_its_own_loader_directory(tmp_path, monkeypatch):
  lookup = DesktopLookup()
  module_dir = tmp_path / 'modules'
  module_dir.mkdir()
  lookup.module_dir = str(module_dir)
  constructed = []

  class RecordingLookup:
    def __init__(self, **kwargs):
      self.module_directory = kwargs['module_directory']
      constructed.append(self)

  monkeypatch.setattr(django_mako, 'TemplateLookup', RecordingLookup)

  desktop_loader = lookup._get_loader('desktop')
  filebrowser_loader = lookup._get_loader('filebrowser')

  assert desktop_loader is not filebrowser_loader
  assert desktop_loader is lookup.loaders['desktop']
  assert filebrowser_loader is lookup.loaders['filebrowser']
  assert len(constructed) == 2
  assert desktop_loader.module_directory == os.path.join(str(module_dir), 'desktop')
  assert filebrowser_loader.module_directory == os.path.join(str(module_dir), 'filebrowser')


def test_module_dir_creation_is_logged_once(tmp_path, monkeypatch, caplog):
  lookup = DesktopLookup()
  created = _redirect_mkdtemp(monkeypatch, tmp_path)
  _stub_atexit(monkeypatch)
  logger = logging.getLogger('desktop.lib.django_mako')
  monkeypatch.setattr(logger, 'disabled', False)

  with caplog.at_level(logging.INFO, logger='desktop.lib.django_mako'):
    lookup._get_module_dir()
    lookup._get_module_dir()

  records = [
    record
    for record in caplog.records
    if record.name == 'desktop.lib.django_mako' and 'Created Mako module directory' in record.getMessage()
  ]
  assert len(records) == 1
  assert created[0] in records[0].getMessage()
