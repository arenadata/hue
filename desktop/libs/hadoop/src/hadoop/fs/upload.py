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

"""
Classes for a custom upload handler to stream into HDFS.
"""

import os
import time
import errno
import logging
import tempfile
import posixpath
import unicodedata
from builtins import object

from django.core.files.uploadhandler import FileUploadHandler, StopFutureHandlers, StopUpload, UploadFileException
from django.utils.translation import gettext as _

import hadoop.cluster
from desktop.lib import fsmanager, upload_lifecycle
from desktop.lib.exceptions_renderable import PopupException
from desktop.lib.fsmanager import get_client
from desktop.lib.temp_paths import ARCHIVE_TEMP_PREFIX
from desktop.lib.upload_lifecycle import is_safe_upload_id
from filebrowser.conf import RESTRICT_FILE_EXTENSIONS
from filebrowser.utils import (
  calculate_total_size,
  generate_chunks,
  get_archive_upload_tempdir,
  get_expected_chunk_part_size,
  validate_chunk_destination,
  validate_chunk_filename,
)
from hadoop.conf import UPLOAD_CHUNK_SIZE
from hadoop.fs.exceptions import WebHdfsException

LOG = logging.getLogger()

UPLOAD_SUBDIR = 'hue-uploads'

CHUNK_UPLOAD_PATHS = frozenset((
  '/filebrowser/upload/chunks',
  '/filebrowser/upload/chunks/file',
  '/api/v1/storage/upload/chunks',
))


def _chunk_request_path(request):
  return (getattr(request, 'path_info', '') or request.META.get('PATH_INFO', '') or getattr(request, 'path', '')).rstrip('/')


def _is_chunk_endpoint_path(request):
  return '/upload/chunks' in _chunk_request_path(request)


def _is_chunk_request(request):
  # The qquuid is part of the chunk protocol, but only the exact chunk endpoint may
  # activate the chunk handler. A classic upload with a stray qquuid must still
  # be handled by the storage upload handlers and their extension checks.
  if not request.GET.get('qquuid'):
    return False

  return _chunk_request_path(request) in CHUNK_UPLOAD_PATHS


def _is_hdfs_destination(destination):
  # HDFSfileUploadHandler must not claim a classic upload for a non-HDFS scheme.
  if not destination:
    return True
  return '://' not in destination or destination.lower().startswith('hdfs://')


class LocalFineUploaderChunkedUpload(object):
  def __init__(self, request, *args, **kwargs):
    self._request = request
    self.qquuid = kwargs.get('qquuid')
    self.qqtotalparts = kwargs.get('qqtotalparts')
    self.totalfilesize = kwargs.get('qqtotalfilesize')
    self.file_name = kwargs.get('qqfilename')
    if self.file_name:
      self.file_name = unicodedata.normalize('NFC', self.file_name)  # Normalize unicode
    local = "local:/"
    if local in kwargs.get('dest', ""):
      self.dest = kwargs.get('dest')[len(local):]
    else:
      self.dest = kwargs.get('dest')
    self.file_name = kwargs.get('qqfilename')
    self.filepath = request.fs.join(self.dest, self.file_name)
    self._file = None
    self.chunk_size = 0

  def check_access(self):
    pass

  def upload_chunks(self):
    pass

  def upload(self):
    self.check_access()
    self.upload_chunks()


class HDFSFineUploaderChunkedUpload(object):
  def __init__(self, request, *args, **kwargs):
    self._request = request
    self.qquuid = kwargs.get('qquuid')
    self.qqtotalparts = kwargs.get('qqtotalparts')
    self.totalfilesize = kwargs.get('qqtotalfilesize')
    self.file_name = kwargs.get('qqfilename')
    if self.file_name:
      self.file_name = unicodedata.normalize('NFC', self.file_name)  # Normalize unicode
    self.dest = kwargs.get('dest')
    self.file_name = kwargs.get('qqfilename')
    if kwargs.get('filepath', None):
      self.filepath = kwargs.get('filepath')
    else:
      self.filepath = request.fs.join(self.dest, self.file_name)
      kwargs['filepath'] = self.filepath
    self._file = None
    if kwargs.get('chunk_size', None):
      self.chunk_size = kwargs.get('chunk_size')

  def check_access(self):
    if self._request.fs.isdir(self.dest) and posixpath.sep in self.file_name:
      raise PopupException(_('HDFSFineUploaderChunkedUpload: Sorry, no "%(sep)s" in the filename %(name)s.' %
                             {'sep': posixpath.sep, 'name': self.file_name}))

    fs = fsmanager.get_filesystem('default')
    if not fs:
      logging.warning('HDFSFineUploaderChunkedUpload: No HDFS set for HDFS upload')
      raise PopupException(_('HDFSFineUploaderChunkedUpload: No HDFS set for HDFS upload'))
    else:
      fs.setuser(self._request.user.username)
      self.chunk_size = fs.get_upload_chuck_size(self.dest) if self.dest else UPLOAD_CHUNK_SIZE.get()
      logging.debug("Chunk size = %d" % self.chunk_size)

    if self.totalfilesize != calculate_total_size(self.qquuid, self.qqtotalparts):
      raise PopupException(_('HDFSFineUploaderChunkedUpload: Sorry, the file size is not correct. %(name)s %(qquuid)s %(size)s') %
                            {'name': self.file_name, 'qquuid': self.qquuid, 'size': self.totalfilesize})

  def upload_chunks(self):
    self._file = HDFStemporaryUploadedFile(self._request, self.file_name, self.dest)
    logging.debug('HDFSFineUploaderChunkedUpload: Upload attempt to %s' % (self._file.get_temp_path(),))
    for i, (chunk, total) in enumerate(generate_chunks(self.qquuid, self.qqtotalparts, default_write_size=self.chunk_size), 1):
      logging.debug("HDFSFineUploaderChunkedUpload: uploading file %s, part %d, size %d, dest: %s" %
                    (self.file_name, i, total, self.dest))
      self._file.write(chunk)
      percentcomplete = int((total * 100) / self.totalfilesize)
      logging.debug("HDFSFineUploaderChunkedUpload: progress %d" % percentcomplete)
    self._file.flush()
    self._file.finish_upload(self.totalfilesize)
    self._file._do_cleanup = False
    self._file.close()

    try:
      self._request.fs.upload(file=self._file, path=self.dest, username=self._request.user.username)
    except IOError as ex:
      already_exists = False
      try:
        already_exists = self._request.fs.exists(self.dest)
      except Exception:
        pass
      if already_exists:
        msg = _('Destination %(name)s already exists.') % {'name': self.filepath}
      else:
        msg = _('Copy to %(name)s failed: %(error)s') % {'name': self.filepath, 'error': ex}
      raise PopupException(msg)

  def upload(self):
    self.check_access()
    self.upload_chunks()


class HDFSerror(UploadFileException):
  pass


class HDFStemporaryUploadedFile(object):
  """
  A temporary HDFS file to store upload data.
  This class does not have any file read methods.
  """
  def __init__(self, request, name, destination):
    self.name = name
    self.size = None
    self._do_cleanup = False
    try:
      self._fs = request.fs
    except AttributeError:
      self._fs = hadoop.cluster.get_hdfs()

    # Don't want to handle this upload if we don't have an HDFS
    if not self._fs:
      raise HDFSerror(_("No HDFS found"))

    # We want to set the user to be the user doing the upload
    self._fs.setuser(request.user.username)
    self._path = self._fs.mkswap(name, suffix='tmp', basedir=destination)

    # Check access permissions before attempting upload
    try:
      self._fs.check_access(destination, 'rw-')
    except WebHdfsException as e:
      LOG.exception(e)
      raise HDFSerror(_('User %s does not have permissions to write to path "%s".') % (request.user.username, destination))

    if self._fs.exists(self._path):
      self._fs._delete(self._path)
    self._file = self._fs.open(self._path, 'w')

    self._do_cleanup = True

  def __del__(self):
    if self._do_cleanup:
      # Do not do cleanup here. It's hopeless. The self._fs threadlocal states
      # are going to be all wrong.

      # TODO: Check if this is required with new upload handler flow
      LOG.debug(f"Check for left-over upload file for cleanup if the upload op was unsuccessful: {self._path}")

  def get_temp_path(self):
    return self._path

  def finish_upload(self, size):
    try:
      self.size = size
      self.close()
    except Exception as ex:
      LOG.exception('Error uploading file to %s' % (self._path,))
      raise

  def remove(self):
    try:
      self._fs.remove(self._path, True)
      self._do_cleanup = False
    except IOError as ex:
      if ex.errno != errno.ENOENT:
        LOG.exception('Failed to remove temporary upload file "%s". Please cleanup manually: %s' % (self._path, ex))

  def write(self, data):
    self._file.write(data)

  def flush(self):
    self._file.flush()

  def close(self):
    self._file.close()


class FineUploaderChunkedUploadHandler(FileUploadHandler):
  """
  A custom file upload handler for handling chunked uploads using FineUploader.

  Attributes:
  - qquuid (str): The unique identifier for the uploaded file.
  - qqpartindex (int): The index of the current chunk being uploaded.
  - qqpartbyteoffset (int): The byte offset of the current chunk within the file.
  - qqtotalfilesize (int): The total size of the uploaded file.
  - qqtotalparts (int): The total number of chunks that make up the file.
  - qqfilename (str): The name of the uploaded file.
  - qqchunksize (int): The size of each chunk being uploaded.
  """
  def __init__(self, request=None, *args, **kwargs):
    super().__init__(request, *args, **kwargs)
    # Capture FineUploader parameters from the request. Only chunk endpoint requests
    # parse the numeric parameters, so an unrelated multipart request with a malformed
    # qq* parameter cannot fail during handler construction.
    self.qquuid = self.request.GET.get('qquuid', "")
    self.qqfilename = self.request.GET.get('qqfilename', "")
    self.qqpartindex = 0
    self.qqpartbyteoffset = 0
    self.qqtotalfilesize = 0
    self.qqtotalparts = 1
    self.qqchunksize = 0
    self._starttime = time.time()
    self._temp_file = None
    self._temp_path = None
    self._expected_field_name = self.request.GET.get('inputName') or 'hdfs_file'
    self._is_chunk_upload = (
      is_safe_upload_id(self.qquuid)
      and _is_chunk_request(self.request)
      and self._expected_field_name == 'hdfs_file'
    )
    if self._is_chunk_upload:
      try:
        validate_chunk_destination(self.request.GET.get('dest'))
        validate_chunk_filename(self.qqfilename)
      except ValueError as error:
        LOG.warning('Ignoring chunk upload %s: %s', self.qquuid, error)
        self._is_chunk_upload = False

    if self._is_chunk_upload:
      try:
        self.qqpartindex = int(self.request.GET.get('qqpartindex', 0))
        self.qqpartbyteoffset = int(self.request.GET.get('qqpartbyteoffset', 0))
        self.qqtotalfilesize = int(self.request.GET.get('qqtotalfilesize', 0))
        self.qqtotalparts = int(self.request.GET.get('qqtotalparts', 1))
        self.qqchunksize = int(self.request.GET.get('qqchunksize', 0))
      except (TypeError, ValueError):
        self._is_chunk_upload = False
      if (
        self.qqtotalparts < 1
        or not 0 <= self.qqpartindex < self.qqtotalparts
        or self.qqpartbyteoffset < 0
        or self.qqtotalfilesize < 0
        or self.qqchunksize < 0
        or (self.qqtotalparts > 1 and self.qqchunksize == 0)
      ):
        self._is_chunk_upload = False

    self._archive_tempdir = None
    self._invalid_archive_tempdir = False
    self._upload_lock = None
    self._marker_refreshed = False
    self._username = getattr(getattr(self.request, 'user', None), 'username', None)
    if self._is_chunk_upload:
      try:
        self._archive_tempdir = get_archive_upload_tempdir(create=True)
      except ValueError as error:
        LOG.error('Stopping chunk upload %s: %s', self.qquuid, error)
        self._invalid_archive_tempdir = True
        self._is_chunk_upload = False

    self.chunk_file_path = (
      os.path.join(self._archive_tempdir, f'{self.qquuid}_{self.qqpartindex}')
      if self._is_chunk_upload else None
    )
    self._expected_size = get_expected_chunk_part_size(self.qqchunksize, self.qqtotalfilesize)

  def _acquire_upload_lock(self):
    if self._upload_lock is None and self._is_chunk_upload and self._archive_tempdir and self.qquuid:
      self._upload_lock = upload_lifecycle.upload_lock(self._archive_tempdir, self.qquuid, shared=True)
      self._upload_lock.acquire()

  def _release_upload_lock(self):
    if self._upload_lock is not None:
      self._upload_lock.release()
      self._upload_lock = None

  def _write_marker(self, refresh=False):
    if not self._is_chunk_upload or not self._archive_tempdir or not self.qquuid:
      return
    if refresh:
      upload_lifecycle.refresh_marker(
        self._archive_tempdir,
        self.qquuid,
        self.qqtotalparts,
        self.qqtotalfilesize,
        self._username,
        state=upload_lifecycle.STATE_ACTIVE,
      )
    else:
      upload_lifecycle.write_marker(
        self._archive_tempdir,
        self.qquuid,
        self.qqtotalparts,
        self.qqtotalfilesize,
        upload_lifecycle.STATE_ACTIVE,
        self._username,
      )
    self._marker_refreshed = True

  def _refresh_marker(self):
    try:
      self._write_marker(refresh=True)
      self._marker_refreshed = True
    except (upload_lifecycle.UploadOwnershipError, upload_lifecycle.UploadReplayError) as error:
      LOG.warning('Stopping chunk upload %s: %s', self.qquuid, error)
      self._cleanup_temp()
      raise StopUpload()
    except upload_lifecycle.UploadLifecycleError as error:
      LOG.warning('Stopping chunk upload %s: %s', self.qquuid, error)
      self._cleanup_temp()
      raise StopUpload()
    except OSError as error:
      LOG.warning('Cannot refresh upload marker for %s: %s', self.qquuid, error)

  def _cleanup_temp(self):
    self._release_upload_lock()
    if self._temp_file is not None:
      try:
        self._temp_file.close()
      finally:
        self._temp_file = None
    if self._temp_path is not None:
      try:
        os.unlink(self._temp_path)
      except OSError:
        pass
      self._temp_path = None

  def new_file(self, field_name, file_name, *args, **kwargs):
    # Keep this handler passive during handler initialization. For a chunk request
    # receive_data_chunk consumes the body; for a non-chunk request it returns the
    # data to the next handler.
    if self._invalid_archive_tempdir:
      raise StopUpload()

    if self._is_chunk_upload and field_name != self._expected_field_name:
      LOG.warning('Ignoring chunk upload %s: unexpected field name', self.qquuid)
      self._is_chunk_upload = False
      self.chunk_file_path = None
      self._cleanup_temp()
    if self._is_chunk_upload:
      try:
        existing = upload_lifecycle.read_marker(self._archive_tempdir, self.qquuid)
      except (OSError, upload_lifecycle.UploadLifecycleError) as error:
        LOG.warning('Stopping chunk upload %s: %s', self.qquuid, error)
        self._cleanup_temp()
        raise StopUpload()

      try:
        if existing is None:
          # Claim a new upload ID with an exclusive lock so two first parts cannot
          # overwrite each other's ownership.
          with upload_lifecycle.upload_lock(self._archive_tempdir, self.qquuid, shared=False):
            self._write_marker()
        self._acquire_upload_lock()
        if existing is not None:
          self._write_marker(refresh=True)
      except (upload_lifecycle.UploadOwnershipError, upload_lifecycle.UploadReplayError) as error:
        LOG.warning('Stopping chunk upload %s: %s', self.qquuid, error)
        self._cleanup_temp()
        raise StopUpload()
      except upload_lifecycle.UploadLifecycleError as error:
        LOG.warning('Stopping chunk upload %s: %s', self.qquuid, error)
        self._cleanup_temp()
        raise StopUpload()
      except OSError as error:
        LOG.warning('Cannot write upload marker for %s: %s', self.qquuid, error)
      try:
        descriptor, self._temp_path = tempfile.mkstemp(
          prefix=f'{ARCHIVE_TEMP_PREFIX}{self.qquuid}_{self.qqpartindex}.',
          suffix='.tmp',
          dir=self._archive_tempdir,
        )
        self._temp_file = os.fdopen(descriptor, 'wb')
      except OSError as error:
        LOG.error('Cannot prepare chunk temp file for %s: %s', self.qquuid, error)
        self._cleanup_temp()
        raise StopUpload()
    return None

  def receive_data_chunk(self, raw_data, start):
    """
    Receives a chunk of data and writes it to a temporary file.
    Args:
    - raw_data (bytes): The raw data of the chunk being uploaded.
    - start (int): The starting byte offset of the chunk within the file.
    """
    if self._invalid_archive_tempdir:
      raise StopUpload()

    if not self._is_chunk_upload or self._temp_file is None:
      return raw_data

    if not self._marker_refreshed:
      self._refresh_marker()

    try:
      self._temp_file.write(raw_data)
    except OSError as error:
      LOG.error('Cannot write chunk temp file for %s: %s', self.qquuid, error)
      self._cleanup_temp()
      raise StopUpload()

    return None

  def file_complete(self, file_size):
    """
    Called when the entire file has been uploaded and all chunks have been processed.
    Args:
    - file_size (int): The total size of the uploaded file.
    """
    if not self._is_chunk_upload:
      return None

    temp_stat = None
    try:
      if self._temp_file is not None:
        self._temp_file.flush()
        temp_stat = os.fstat(self._temp_file.fileno())
        self._temp_file.close()
        self._temp_file = None
      actual_size = temp_stat.st_size if temp_stat is not None else os.path.getsize(self._temp_path)
      if actual_size != self._expected_size:
        LOG.warning(
          'Discarding chunk %s_%s: expected %s bytes, got %s',
          self.qquuid,
          self.qqpartindex,
          self._expected_size,
          actual_size,
        )
        self._cleanup_temp()
        return None
      os.replace(self._temp_path, self.chunk_file_path)
      self._temp_path = None
      if temp_stat is None:
        temp_stat = os.lstat(self.chunk_file_path)
      self.request.META['chunk_upload_part'] = {
        'path': self.chunk_file_path,
        'size': actual_size,
        'upload_id': self.qquuid,
        'part_index': self.qqpartindex,
        'device': temp_stat.st_dev,
        'inode': temp_stat.st_ino,
      }
      self._release_upload_lock()
    except OSError as error:
      LOG.error('Cannot finalize chunk %s_%s: %s', self.qquuid, self.qqpartindex, error)
      self._cleanup_temp()
      return None

    elapsed = time.time() - self._starttime
    LOG.debug('Uploaded %s bytes %s to in %s seconds' % (file_size, self.chunk_file_path, elapsed))
    return None

  def upload_interrupted(self):
    self._cleanup_temp()

  def upload_complete(self):
    if self._temp_path is not None:
      self._cleanup_temp()


# Deprecated and core logic to be replaced with HDFSNewFileUploadHandler
class HDFSfileUploadHandler(FileUploadHandler):
  """
  Handle file upload by storing data in a temp HDFS file.

  This handler is triggered by any upload field whose name starts with
  "HDFS" (case insensitive).

  In practice, the middlewares (which access the request.REQUEST/POST/FILES objects) triggers
  the upload before reaching the view in case of permissions error. Read about Django
  uploading documentation.

  This might trigger the upload before executing the hue auth middleware. HDFS destination
  permissions will be doing the checks.
  """
  def __init__(self, request):
    FileUploadHandler.__init__(self, request)
    self._file = None
    self._starttime = 0
    self._activated = False
    self._unsupported_destination = False
    self._destination = request.GET.get('dest', None)  # GET param avoids infinite looping
    self.request = request

  def _prepare_fs(self):
    fs = fsmanager.get_filesystem('default')
    if not fs:
      LOG.warning('No HDFS set for HDFS upload')
    else:
      fs.setuser(self.request.user.username)
      FileUploadHandler.chunk_size = (
        fs.get_upload_chuck_size(self._destination) if self._destination else UPLOAD_CHUNK_SIZE.get()
      )
      LOG.debug("Chunk size = %d" % FileUploadHandler.chunk_size)

  def new_file(self, field_name, file_name, *args, **kwargs):
    # Chunk endpoints are handled by FineUploaderChunkedUploadHandler, including
    # malformed/extra chunk paths that the exact allowlist rejects.
    if _is_chunk_endpoint_path(self.request):
      return

    # Detect "HDFS" in the field name.
    if field_name.upper().startswith('HDFS'):
      if not _is_hdfs_destination(self._destination):
        self._unsupported_destination = True
        return
      LOG.info('Using HDFSfileUploadHandler to handle file upload.')
      self._prepare_fs()

      _, file_type = os.path.splitext(file_name)
      if RESTRICT_FILE_EXTENSIONS.get() and file_type.lower() in [ext.lower() for ext in RESTRICT_FILE_EXTENSIONS.get()]:
        err_message = f'Uploading files with type "{file_type}" is not allowed. Hue is configured to restrict this type.'
        LOG.error(err_message)
        raise Exception(err_message)

      try:
        fs_ref = self.request.GET.get('fs', 'default')
        self.request.fs = fsmanager.get_filesystem(fs_ref)
        self.request.fs.setuser(self.request.user.username)
        self._file = HDFStemporaryUploadedFile(self.request, file_name, self._destination)
        LOG.debug('Upload attempt to %s' % (self._file.get_temp_path(),))
        self._activated = True
        self._starttime = time.time()
      except Exception as ex:
        LOG.error("Not using HDFS upload handler: %s" % (ex,))
        self.request.META['upload_failed'] = ex

      raise StopFutureHandlers()

  def receive_data_chunk(self, raw_data, start):
    if self._unsupported_destination:
      return raw_data

    if not self._activated:
      return raw_data

    LOG.debug("HDFSfileUploadHandler receive_data_chunk")

    try:
      self._file.write(raw_data)
      self._file.flush()
      return None
    except IOError:
      LOG.exception('Error storing upload data in temporary file "%s"' % (self._file.get_temp_path(),))
      raise StopUpload()

  def file_complete(self, file_size):
    if not self._activated:
      return None

    try:
      self._file.finish_upload(file_size)
    except IOError:
      LOG.exception('Error closing uploaded temporary file "%s"' % (self._file.get_temp_path(),))
      raise

    elapsed = time.time() - self._starttime
    LOG.info('Uploaded %s bytes to HDFS in %s seconds' % (file_size, elapsed))
    return self._file


class HDFSNewFileUploadHandler(FileUploadHandler):
  """
  Handle file upload by storing data in a temp HDFS file.
  """
  def __init__(self, dest_path, username):
    self.chunk_size = UPLOAD_CHUNK_SIZE.get()
    self._file = None
    self._starttime = 0
    self._destination = dest_path
    self.username = username

    self._fs = self._get_hdfs(self.username)

    LOG.debug("Chunk size = %d" % self.chunk_size)

  def new_file(self, field_name, file_name, *args, **kwargs):
    super(HDFSNewFileUploadHandler, self).new_file(field_name, file_name, *args, **kwargs)

    LOG.info('Using HDFSfileUploadHandler to handle file upload.')
    try:
      self._file = HDFSNewTemporaryUploadedFile(self._fs, file_name, self._destination, self.username)
      LOG.debug('Upload attempt to %s' % (self._file.get_temp_path()))

      self._starttime = time.time()
    except Exception as ex:
      LOG.error("Not using HDFS upload handler: %s" % (ex))
      raise ex

    raise StopFutureHandlers()

  def receive_data_chunk(self, raw_data, start):
    LOG.debug("HDFSfileUploadHandler receive_data_chunk")

    try:
      self._file.write(raw_data)
      self._file.flush()
      return None
    except IOError:
      LOG.exception('Error storing upload data in temporary file "%s"' % (self._file.get_temp_path()))
      raise StopUpload()

  def file_complete(self, file_size):
    try:
      self._file.finish_upload(file_size)
    except IOError:
      LOG.exception('Error closing uploaded temporary file "%s"' % (self._file.get_temp_path()))
      raise

    elapsed = time.time() - self._starttime
    LOG.info('Uploaded %s bytes to HDFS in %s seconds' % (file_size, elapsed))
    return self._file

  def upload_complete(self):
    LOG.debug("HDFSFileUploadHandler: Running after upload complete task")
    original_file_path = self._fs.join(self._destination, self._file.name)
    tmp_file = self._file.get_temp_path()

    self._fs.do_as_user(self.username, self._fs.rename, tmp_file, original_file_path)

  def upload_interrupted(self):
    LOG.debug("HDFSFileUploadHandler: Attempting cleanup after upload interruption")
    if self._file and hasattr(self._file, 'remove'):
      self._file.remove()

  def _get_hdfs(self, username):
    fs = get_client(fs='hdfs', user=username)
    if not fs:
      raise HDFSerror(_("No HDFS found for upload operation."))

    return fs


class HDFSNewTemporaryUploadedFile(object):
  """
  A temporary HDFS file to store upload data.
  This class does not have any file read methods.
  """
  def __init__(self, fs, name, destination, username):
    self.name = name
    self.size = None
    self._do_cleanup = False
    self._fs = fs

    self._path = self._fs.mkswap(name, suffix='tmp', basedir=destination)

    # Check access permissions before attempting upload
    try:
      self._fs.check_access(destination, 'rw-')
    except WebHdfsException as e:
      raise HDFSerror(_('User %s does not have permissions to write to path "%s".') % (username, destination))

    if self._fs.exists(self._path):
      self._fs._delete(self._path)

    self._file = self._fs.open(self._path, 'w')

    self._do_cleanup = True

  def __del__(self):
    if self._do_cleanup:
      # Do not do cleanup here. It's hopeless. The self._fs threadlocal states
      # are going to be all wrong.
      LOG.debug(f"Check for left-over upload file for cleanup if the upload op was unsuccessful: {self._path}")

  def get_temp_path(self):
    return self._path

  def finish_upload(self, size):
    try:
      self.size = size
      self.close()
    except Exception as ex:
      LOG.exception('Error uploading file to %s' % (self._path))
      raise

  def remove(self):
    try:
      self._fs.remove(self._path, skip_trash=True)
      self._do_cleanup = False
    except IOError as ex:
      if ex.errno != errno.ENOENT:
        LOG.exception('Failed to remove temporary upload file "%s". Please cleanup manually: %s' % (self._path, ex))

  def write(self, data):
    self._file.write(data)

  def flush(self):
    self._file.flush()

  def close(self):
    self._file.close()
