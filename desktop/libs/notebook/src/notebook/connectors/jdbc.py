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

from django.utils.translation import gettext as _

from desktop.lib.i18n import force_unicode, smart_str
from librdbms.jdbc import Jdbc, query_and_fetch
from notebook.connectors.base import Api, AuthenticationRequired, QueryError

LOG = logging.getLogger()

# Cache one JDBC connection by user for not saving user credentials
API_CACHE = {}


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
      elif 'Access denied' in message:
        raise AuthenticationRequired('').with_traceback(sys.exc_info()[2])
      else:
        raise QueryError(message).with_traceback(sys.exc_info()[2])

  return decorator


class JdbcApi(Api):

  def __init__(self, user, interpreter=None):
    global API_CACHE
    Api.__init__(self, user, interpreter=interpreter)

    self.db = None
    self.options = interpreter['options']
    self.row_limit = self.options.get('row_limit', 1000)
    self.java_home = self._resolve_java_home()

    if 'enable_auth_form' in self.options and self.options['enable_auth_form'] == 'False':
      self.options['password'] = ''

    if self.cache_key in API_CACHE:
      self.db = API_CACHE[self.cache_key]
    elif 'password' in self.options:
      username = self.user.username
      impersonation_property = self.options.get('impersonation_property')
      self.db = API_CACHE[self.cache_key] = Jdbc(self.options['driver'], self.options['url'], username, self.options['password'],
        impersonation_property=impersonation_property, impersonation_user=username, java_home=self.java_home)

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
    global API_CACHE
    props = super(JdbcApi, self).create_session(lang, properties)

    properties = dict([(p['name'], p['value']) for p in properties]) if properties is not None else {}
    props['properties'] = {}  # We don't store passwords

    if self.db is None or not self.db.test_connection(throw_exception='password' not in properties):
      if 'password' in properties:
        props['properties'] = {'user': self.user.username}
        self._login_from_the_form(properties.pop('password'))

    if self.db is None:
      raise AuthenticationRequired()

    return props

  def _jdbc_of_the_form(self, password):
    """The connection of the form: the login and the impersonation are the user of Hue."""
    user = self.user.username
    return Jdbc(self.options['driver'], self.options['url'], user, password,
                impersonation_property=self.options.get('impersonation_property'), impersonation_user=user,
                java_home=self.java_home)

  def _check_the_form(self):
    """What an interpreter asks before it takes a password of the form. Nothing by default."""

  def _login_from_the_form(self, password):
    """The connection of the form is kept for this interpreter and user only when the engine takes
    the password. One that is refused stops its gateway: nothing keeps it."""
    self._check_the_form()
    candidate = self._jdbc_of_the_form(password)
    try:
      candidate.test_connection(throw_exception=True)
    except BaseException:
      try:
        candidate.shutdown()
      except Exception:
        LOG.warning("The gateway of a refused connection of the form could not be stopped")
      raise
    self.db = API_CACHE[self.cache_key] = candidate

  @staticmethod
  def _password_of_the_session(notebook, snippet):
    """The password the editor carries in the session of the snippet, None when there is none.

    The editor keeps what the user typed in the form in the session of the request and sends it
    with every execute. A server process that answered no form has no connection of its own: another
    gunicorn worker, another replica, or the same worker after gunicorn recycled it. It takes the
    password from there."""
    for session in notebook.get('sessions') or []:
      if session.get('type') != snippet['type']:
        continue
      for prop in session.get('properties') or []:
        if isinstance(prop, dict) and prop.get('name') == 'password':
          return prop.get('value')
    return None

  @query_error_handler
  def execute(self, notebook, snippet):
    if self.db is None:
      password = self._password_of_the_session(notebook, snippet)
      if password is None:
        raise AuthenticationRequired()
      self._login_from_the_form(password)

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
    return '%s-%s' % (self.interpreter['name'], self.user.username)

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
