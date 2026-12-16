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
#
# Adapted from http://code.google.com/p/django-mako/source/browse/trunk/djangomako/shortcuts.py

import os
import atexit
import shutil
import logging
import tempfile
import threading

import django.template
from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.http import HttpResponse
from django.template.context_processors import csrf
from mako.lookup import TemplateCollection, TemplateLookup

from desktop.lib import apputil, i18n
from desktop.lib.temp_paths import MAKO_DIR_PREFIX

register = django.template.Library()

ENCODING_ERRORS = 'replace'

# Things to automatically import into all template namespaces
IMPORTS = [
  "from django.utils.html import escape",
  "from desktop.lib.django_mako import url",
  "from desktop.lib.django_mako import csrf_token",
  "from desktop.lib.django_mako import static",
]


class DesktopLookup(TemplateCollection):
  """
  Template loader for Mako which uses the app-specific
  template directories, and sets up our default options.

  The core desktop template dir is automatically searched for templates.
  """
  def __init__(self):
    self.loaders = {}
    self.module_dir = None
    self.desktop_template_dir = os.path.join(os.path.dirname(__file__), '../templates')
    # RLock keeps loader construction reentrant if it ever triggers a template
    # lookup from the same thread.
    self._lock = threading.RLock()

  def _get_module_dir(self):
    module_dir = self.module_dir
    if module_dir is not None:
      return module_dir

    # Lazily find a temp dir for module_dir.
    # This laziness is important because at initialization time
    # we might still be running as root during desktop startup
    # and thus the temp dir would be owned as root, not the
    # unpriveleged user!
    created = None
    with self._lock:
      if self.module_dir is None:
        module_dir = tempfile.mkdtemp(prefix='%s%d_' % (MAKO_DIR_PREFIX, os.getpid()))
        atexit.register(shutil.rmtree, module_dir, ignore_errors=True)
        self.module_dir = module_dir
        created = module_dir
      module_dir = self.module_dir

    if created is not None:
      # Resolve lazily: rungunicornserver calls basic_logging()/fileConfig with
      # disable_existing_loggers=True after this module has been imported, which would disable
      # a module-level logger.
      logging.getLogger(__name__).info('Created Mako module directory %s', created)
    return module_dir

  def _get_loader(self, app):
    loader = self.loaders.get(app)
    if loader is not None:
      return loader

    # Import outside the lock: module import is idempotent and may take an
    # arbitrary amount of time or acquire the interpreter import lock.
    app_module = __import__(app)
    app_dir = os.path.dirname(app_module.__file__)
    app_template_dir = os.path.join(app_dir, 'templates')
    module_dir = self._get_module_dir()

    with self._lock:
      loader = self.loaders.get(app)
      if loader is not None:
        return loader

      loader = TemplateLookup(directories=[app_template_dir, self.desktop_template_dir],
                              module_directory=os.path.join(module_dir, app),
                              output_encoding=i18n.get_site_encoding(),
                              input_encoding=i18n.get_site_encoding(),
                              encoding_errors=ENCODING_ERRORS,
                              default_filters=['unicode', 'escape'],
                              imports=IMPORTS)
      # TODO(philip): Make a django_aware default filter, that understands
      # django safe strings.  See http://www.makotemplates.org/docs/filtering.html.
      self.loaders[app] = loader
      return loader

  def get_template(self, uri):
    app = apputil.get_current_app()
    if not app:
      raise Exception("no app!")

    real_loader = self._get_loader(app)
    return real_loader.get_template(uri)


lookup = DesktopLookup()


def render_to_string_test(template_name, django_context):
  """
  In tests, send a template rendered signal.  This puts
  the template context into HttpResponse.context when
  you use Client.get().  Django's templating libraries
  do similar work (search for template_rendered).
  """
  from django.test import signals
  signals.template_rendered.send(sender=None, template=template_name, context=django_context)
  return render_to_string_normal(template_name, django_context)


def render_to_string_normal(template_name, django_context):
  data_dict = dict()
  if isinstance(django_context, django.template.context.Context):
    for d in reversed(django_context.dicts):
      if d:
        data_dict.update(d)
    data_dict.update({'request': django_context.request})
  else:
    data_dict = django_context

  template = lookup.get_template(template_name)
  data_dict = dict([(str(k), data_dict.get(k)) for k in list(data_dict.keys())])
  result = template.render(**data_dict)
  return i18n.smart_str(result)

# This variable is overridden in test code.


render_to_string = render_to_string_normal


def render_to_response(template_name, data_dictionary, **kwargs):
  """
  Returns a HttpResponse whose content is filled with the result of calling
  lookup.get_template(args[0]).render with the passed arguments.
  """
  return HttpResponse(render_to_string(template_name, data_dictionary), **kwargs)


def url(view_name, *args, **view_args):
  """URL tag for use in templates - like {% url ... %} in django"""
  from django.urls import reverse
  return reverse(view_name, args=args, kwargs=view_args)


def csrf_token(request):
  """
  Returns the rendered common footer
  """
  csrf_token = str(csrf(request)["csrf_token"])
  return str.format("<input type='hidden' name='csrfmiddlewaretoken' value='{0}' />", csrf_token)


def static(path):
  """
  Returns the URL to a file using the staticfiles's storage engine
  """
  try:
    return staticfiles_storage.url(path)
  except ValueError:
    # django.contrib.staticfiles raises a ValueError if the file we are looking
    # for is not in the staticfiles directory. This will result in a 500 error
    # in a mako script, which is a little unfriendly. Instead we'll return a
    # path to a non-existing file so the template renders and we can see the
    # missing file in the logs.
    return settings.STATIC_URL + path
