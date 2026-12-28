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

import sys
import logging
from builtins import object
from collections import namedtuple

from django.utils.translation import gettext as _

from desktop.conf import KERBEROS
from desktop.lib.i18n import force_unicode, smart_str
from librdbms.jdbc import CleanupError, Jdbc, query_and_fetch
from notebook.connectors.base import Api, AuthenticationRequired, QueryError

LOG = logging.getLogger()

# One Jdbc per interpreter and user: the holder of the credentials and of the gateway, never of a
# connection (every operation opens its own). The key is the type, the id and the name of the
# interpreter, and the user, so no two interpreters read as one.
API_CACHE = {}
# An entry of the cache: the Jdbc, and the options of the interpreter it was built from. They
# travel in one entry, so a request never matches a Jdbc against the record of another.
Kept = namedtuple('Kept', 'built_from db')
# What a Jdbc is built from, read once: the record of the cache and the Jdbc come from one
# snapshot, so the entry never describes settings the Jdbc was not built with.
Settings = namedtuple('Settings', 'driver url impersonation_property login java_home credential '
                                 'kerberos impersonation_off user account')


def query_error_handler(func):
  def decorator(*args, **kwargs):
    try:
      return func(*args, **kwargs)
    except AuthenticationRequired as e:
      raise e
    except Exception as e:
      message = force_unicode(smart_str(e))
      if 'error occurred while trying to connect to the Java server' in message:
        raise QueryError(_('%s: is the DB Proxy server running?') % message).with_traceback(sys.exc_info()[2])
      elif 'Access denied' in message and not getattr(args[0].db, 'kerberos', False) and not isinstance(e, CleanupError):
        # Not for a Jdbc of Kerberos: the refusal of its engine is a missing right, and a password
        # would not help. The mode is the one the Jdbc was built with, not the one of the settings
        # by now.
        raise AuthenticationRequired('').with_traceback(sys.exc_info()[2])
      else:
        raise QueryError(message).with_traceback(sys.exc_info()[2])

  return decorator


class JdbcApi(Api):

  def __init__(self, user, interpreter=None):
    Api.__init__(self, user, interpreter=interpreter)

    self.db = None
    self.options = interpreter['options']
    self.row_limit = self.options.get('row_limit', 1000)
    self.java_home = self._resolve_java_home()

    if 'enable_auth_form' in self.options and self.options['enable_auth_form'] == 'False':
      self.options['password'] = ''

    # The settings are read once: the gate, the Jdbc and its record come from one snapshot.
    settings = self._settings()
    self.db = self._db_of_the_cache(settings)
    if self.db is None and (settings.credential != 'form' or settings.kerberos):
      self._keep(self._jdbc(settings, self._configured_password(settings)), settings)

  def _db_of_the_cache(self, settings):
    """The Jdbc kept for this interpreter and user, when it was built from the settings of the
    snapshot. The options can change while Hue runs, and a Jdbc carries the ones it was built
    with."""
    kept = API_CACHE.get(self.cache_key)
    if kept is not None and kept.built_from == settings:
      return kept.db

  def _keep(self, db, built_from):
    """`built_from` is what the Jdbc was built from, taken before it was built: the options can
    change while the engine is probed, and the entry must not describe what they are now."""
    API_CACHE[self.cache_key] = Kept(built_from, db)
    self.db = db

  def _settings(self):
    """The settings of the interpreter as they are now, read once for a Jdbc and its record."""
    return Settings(
        driver=self.options.get('driver'), url=self.options.get('url'),
        impersonation_property=self.options.get('impersonation_property'), login=self._login_username(),
        java_home=self.java_home, credential=self._credential(), kerberos=self._authenticates_by_kerberos(),
        impersonation_off=self._impersonation_is_off(), user=self.options.get('user'), account=self._login_account()
    )

  @staticmethod
  def _configured_password(settings):
    """The password of the settings as the snapshot read it: not a second reading of the options."""
    return settings.credential[1] if settings.credential != 'form' else ''

  def _credential(self):
    """The password of the settings, when the interpreter carries one: a Jdbc built for it is
    not reused once it changes or goes. Without one the password comes from the form of the
    session, which replaces it in place."""
    if 'password' in self.options:
      return ('settings', self.options['password'])
    return 'form'

  def _login_username(self):
    # The name the engine is asked for.
    return self.user.username

  def _authenticates_by_kerberos(self):
    return self.options.get('auth_type') == 'kerberos'

  def _impersonation_is_off(self):
    """Only an explicit false switches it off, in the spellings an ini can carry. Zero is not
    one: it equals False for Python and would switch it off by accident."""
    value = self.options.get('impersonation')
    return value is False or (isinstance(value, str) and value.lower() == 'false')

  def _jdbc(self, settings, password):
    """The connection of the interface, built from one snapshot of the settings. The login is the
    one of the snapshot (`user` of the options, else the user of Hue); the session is switched to
    the user who is logged in to Hue, never to that login. An engine with `auth_type=kerberos`
    sends no password: the driver reads the ticket of Hue, the account is the one of the snapshot
    (the `user` of the options, else the first component of the principal of Hue, else `hue`), and
    `impersonation` (on unless it is set to false) switches the session."""
    if settings.kerberos:
      return Jdbc(
          settings.driver, settings.url, settings.account, None,
          impersonation_property=None, impersonation_user=self.user.username, java_home=settings.java_home,
          kerberos=True,
          session_user=None if settings.impersonation_off else self.user.username
      )
    return Jdbc(
        settings.driver, settings.url, settings.login, password,
        impersonation_property=settings.impersonation_property, impersonation_user=self.user.username,
        java_home=settings.java_home
    )

  def _login_account(self):
    account = self.options.get('user')
    if not account:
      # The first component of the principal of Hue: without its instance and without its realm.
      account = (KERBEROS.HUE_PRINCIPAL.get() or '').split('/')[0].split('@')[0] or 'hue'
    return account

  def _resolve_java_home(self):
    service = self.options.get('java_runtime_service')
    if not service:
      return None

    from desktop.lib.runtime_utils import resolve_java_home
    java_home = resolve_java_home(service=service)
    if not java_home:
      LOG.warning(
        "Could not resolve JAVA_HOME for interpreter '%s' (java_runtime_service='%s'); using default java",
        self.interpreter.get('name'), service)
    return java_home

  def create_session(self, lang=None, properties=None):
    props = super(JdbcApi, self).create_session(lang, properties)

    properties = dict([(p['name'], p['value']) for p in properties]) if properties is not None else {}
    props['properties'] = {}  # We don't store passwords

    # The settings are read once, before the engine is probed.
    settings = self._settings()
    # A Kerberos engine has no password to ask for: its refusal is raised at once, and is not
    # answered by a form and a second connection.
    probe_raises = 'password' not in properties or settings.kerberos
    if self.db is None or not self.db.test_connection(throw_exception=probe_raises):
      if 'password' in properties and not settings.kerberos:
        user = self.user.username
        props['properties'] = {'user': user}
        # Kept for the interpreter and the user only when the engine takes the password: one
        # that is refused would close the way to the next attempt.
        # The Jdbc of the form logs in as the user of Hue, as the form path always did; the
        # record stays the one of the settings, so the next request finds the entry.
        candidate = self._jdbc(settings._replace(login=user), properties.pop('password'))
        candidate.test_connection(throw_exception=True)
        self._keep(candidate, settings)

    if self.db is None:
      raise AuthenticationRequired()

    return props

  @query_error_handler
  def execute(self, notebook, snippet):
    if self.db is None:
      raise AuthenticationRequired()

    data, description = query_and_fetch(self.db, snippet['statement'], self.row_limit)
    has_result_set = data is not None

    return {
      'sync': True,
      'has_result_set': has_result_set,
      'result': {
        'has_more': False,
        'data': data if has_result_set else [],
        'meta': [{
          'name': col[0],
          'type': col[1],
          'comment': ''
        } for col in description] if has_result_set else [],
        'type': 'table'
      }
    }

  @query_error_handler
  def check_status(self, notebook, snippet):
    return {'status': 'available'}

  def _fetch_result(self, cursor):
    return {}

  @query_error_handler
  def fetch_result_metadata(self):
    pass

  @query_error_handler
  def cancel(self, notebook, snippet):
    return {'status': 0}

  @query_error_handler
  def close_statement(self, notebook, snippet):
    return {'status': -1}

  @query_error_handler
  def autocomplete(self, snippet, database=None, table=None, column=None, nested=None, operation=None):
    if self.db is None:
      raise AuthenticationRequired()

    assist = self._createAssist(self.db)
    response = {'status': -1}

    if database is None:
      response['databases'] = assist.get_databases()
    elif table is None:
      tables = assist.get_tables_full(database)
      response['tables'] = [table['name'] for table in tables]
      response['tables_meta'] = tables
    else:
      columns = assist.get_columns_full(database, table)
      response['columns'] = [col['name'] for col in columns]
      response['extended_columns'] = columns

    response['status'] = 0
    return response

  @query_error_handler
  def get_sample_data(self, snippet, database=None, table=None, column=None, nested=None, is_async=False, operation=None):
    if self.db is None:
      raise AuthenticationRequired()

    assist = self._createAssist(self.db)
    response = {'status': -1, 'result': {}}

    sample_data, description = assist.get_sample_data(database, table, column, nested)

    if sample_data or description:
      response['status'] = 0
      response['headers'] = [col[0] for col in description] if description else []
      response['full_headers'] = [{
        'name': col[0],
        'type': col[1],
        'comment': ''
      } for col in description]
      response['rows'] = sample_data if sample_data else []
    else:
      response['message'] = _('Failed to get sample data.')

    return response

  @property
  def cache_key(self):
    # The name is a display name and two interpreters can share it: the type is the key of the
    # section of the ini or the id of a connector, the id tells two computes of one dialect apart.
    return (self.interpreter.get('type'), self.interpreter.get('id'),
            self.interpreter.get('name'), self.user.username)

  def _createAssist(self, db):
    return Assist(db)


class Assist(object):

  def __init__(self, db):
    self.db = db

  def get_databases(self):
    dbs, description = query_and_fetch(self.db, 'SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA')
    return [db[0] and db[0].strip() for db in dbs]

  def get_tables(self, database, table_names=[]):
    tables = self.get_tables_full(database, table_names)
    return [table['name'] for table in tables]

  def get_tables_full(self, database, table_names=[]):
    try:
      tables, description = query_and_fetch(self.db,
        "SELECT TABLE_NAME, TABLE_COMMENT FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA='%s'" % database)
      return [{"comment": table[1] and table[1].strip(), "type": "Table", "name": table[0] and table[0].strip()} for table in tables]
    except Exception as e:
      if 'TABLE_COMMENT' in str(e).upper():
        LOG.warning('TABLE_COMMENT field does not exist in INFORMATION_SCHEMA.TABLES')
        tables, description = query_and_fetch(self.db,
          "SELECT TABLE_NAME, NULL as TABLE_COMMENT FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA='%s'" % database)
        return [{"comment": table[1] and table[1].strip(), "type": "Table", "name": table[0] and table[0].strip()} for table in tables]
      else:
        LOG.error(f'Unable to get tables for "{database}":', exc_info=True)

  def get_columns(self, database, table):
    columns = self.get_columns_full(database, table)
    return [col['name'] for col in columns]

  def get_columns_full(self, database, table):
    try:
      columns, description = query_and_fetch(self.db,
        "SELECT COLUMN_NAME, DATA_TYPE, COLUMN_COMMENT FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='%s' AND TABLE_NAME='%s'" % (
          database, table))
      return [{"comment": col[2] and col[2].strip(), "type": col[1], "name": col[0] and col[0].strip()} for col in columns]
    except Exception as e:
      if 'COLUMN_COMMENT' in str(e).upper():
        LOG.warning('COLUMN_COMMENT field does not exist in INFORMATION_SCHEMA.COLUMNS')
        columns, description = query_and_fetch(self.db,
          "SELECT COLUMN_NAME, DATA_TYPE, NULL as COLUMN_COMMENT FROM INFORMATION_SCHEMA.COLUMNS "
          "WHERE TABLE_SCHEMA='%s' AND TABLE_NAME='%s'" % (
            database, table))
        return [{"comment": col[2] and col[2].strip(), "type": col[1], "name": col[0] and col[0].strip()} for col in columns]
      else:
        LOG.error(f'Unable to get columns for "{database}.{table}":', exc_info=True)

  def get_sample_data(self, database, table, column=None, nested=None):
    column = column or '*'
    # data, description =  query_and_fetch(self.db, 'SELECT %s FROM %s.%s limit 100' % (column, database, table))
    # response['rows'] = data
    # response['columns'] = []
    try:
      return query_and_fetch(self.db, 'SELECT %s FROM %s.%s limit 100' % (column, database, table))
    except Exception as e:
      if 'SQLServerException' in str(e) and '100' in str(e):
        LOG.warn('Seems like SQLServer is use, LIMIT condition does not exist')
        return query_and_fetch(self.db, 'SELECT TOP 100 %s FROM %s.%s' % (column, database, table))


class FixedResultSet(object):

  def __init__(self, data, metadata):
    self.data = data
    self.metadata = metadata
    self.has_more = False

  def cols(self):
    return [str(col[0]) for col in self.metadata]

  def rows(self):
    return self.data if self.data is not None else []


class FixedResult(object):

  def __init__(self, data, metadata):
    self.data = data
    self.metadata = metadata

  def fetch(self, handle=None, start_over=None, rows=None):
    return FixedResultSet(self.data, self.metadata)
