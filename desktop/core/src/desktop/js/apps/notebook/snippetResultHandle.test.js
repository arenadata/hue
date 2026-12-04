// Licensed to Cloudera, Inc. under one
// or more contributor license agreements.  See the NOTICE file
// distributed with this work for additional information
// regarding copyright ownership.  Cloudera, Inc. licenses this file
// to you under the Apache License, Version 2.0 (the
// "License"); you may not use this file except in compliance
// with the License.  You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { applyFetchedResult, syncHandleCursor } from './snippetResultHandle';

describe('syncHandleCursor', () => {
  it('should copy next_uri and row_count from an intermediate result page', () => {
    const handle = { next_uri: 'https://trino/v1/statement/executed/q/1', row_count: 0 };
    syncHandleCursor(handle, {
      next_uri: 'https://trino/v1/statement/executed/q/1#hue_off=100',
      row_count: 100
    });
    expect(handle.next_uri).toBe('https://trino/v1/statement/executed/q/1#hue_off=100');
    expect(handle.row_count).toBe(100);
  });

  it('should clear next_uri with null on the last page even when the key is present with null', () => {
    const handle = {
      next_uri: 'https://trino/v1/statement/executed/q/2#hue_off=200',
      row_count: 200
    };
    syncHandleCursor(handle, { next_uri: null, row_count: 250 });
    expect(handle.next_uri).toBeNull();
    expect(handle.row_count).toBe(250);
  });

  it('should fall back to the given row_count when the source has no row_count', () => {
    const handle = { next_uri: 'https://trino/v1/statement/queued/q/1', row_count: 42 };
    syncHandleCursor(
      handle,
      { status: 'waiting', next_uri: 'https://trino/v1/statement/queued/q/2' },
      0
    );
    expect(handle.next_uri).toBe('https://trino/v1/statement/queued/q/2');
    expect(handle.row_count).toBe(0);
  });

  it('should leave the handle untouched when the source has no next_uri key', () => {
    const handle = { has_result_set: true, row_count: 7 };
    syncHandleCursor(handle, { data: [], has_more: false });
    expect(handle).toEqual({ has_result_set: true, row_count: 7 });
    expect('next_uri' in handle).toBe(false);
  });

  it('should not throw on null handle or missing source', () => {
    expect(() => syncHandleCursor(null, { next_uri: 'x' })).not.toThrow();
    expect(() => syncHandleCursor(undefined, undefined)).not.toThrow();
    expect(() => syncHandleCursor({ next_uri: 'keep' }, null)).not.toThrow();
    expect(() => syncHandleCursor({ next_uri: 'keep' }, undefined)).not.toThrow();
  });
});

describe('applyFetchedResult', () => {
  const staleResponse = {
    next_uri: 'https://trino/v1/statement/executed/old/2',
    row_count: 100
  };
  const makeSnippet = () => ({
    showExecutionAnalysis: jest.fn(),
    loadData: jest.fn()
  });

  it('should apply the response and sync the cursor when the handle is unchanged', () => {
    const handle = { next_uri: 'https://trino/v1/statement/executed/old/1', row_count: 0 };
    const snippet = makeSnippet();

    const applied = applyFetchedResult(handle, handle, staleResponse, 100, snippet);

    expect(applied).toBe(true);
    expect(snippet.showExecutionAnalysis).toHaveBeenCalledWith(true);
    expect(snippet.loadData).toHaveBeenCalledWith(staleResponse, 100);
    expect(handle.next_uri).toBe('https://trino/v1/statement/executed/old/2');
    expect(handle.row_count).toBe(100);
  });

  it('should drop the response when a new execution replaced the handle', () => {
    const handleAtRequest = { next_uri: 'https://trino/v1/statement/executed/old/1', row_count: 0 };
    const currentHandle = { next_uri: 'https://trino/v1/statement/executed/new/1', row_count: 0 };
    const snippet = makeSnippet();

    const applied = applyFetchedResult(handleAtRequest, currentHandle, staleResponse, 100, snippet);

    expect(applied).toBe(false);
    expect(snippet.loadData).not.toHaveBeenCalled();
    expect(snippet.showExecutionAnalysis).not.toHaveBeenCalled();
    expect(currentHandle.next_uri).toBe('https://trino/v1/statement/executed/new/1');
    expect(currentHandle.row_count).toBe(0);
  });

  it('should drop the response when the handle appeared only after the request was issued', () => {
    const snippet = makeSnippet();

    const applied = applyFetchedResult(undefined, { row_count: 0 }, staleResponse, 100, snippet);

    expect(applied).toBe(false);
    expect(snippet.loadData).not.toHaveBeenCalled();
  });

  it('should apply the response when no handle existed at request time and none exists now', () => {
    const snippet = makeSnippet();

    const applied = applyFetchedResult(undefined, undefined, staleResponse, 100, snippet);

    expect(applied).toBe(true);
    expect(snippet.loadData).toHaveBeenCalledWith(staleResponse, 100);
  });

  it('should drop the response when the handle was cleared while the request was in flight', () => {
    const handleAtRequest = { next_uri: 'https://trino/v1/statement/executed/old/1', row_count: 0 };
    const snippet = makeSnippet();

    const applied = applyFetchedResult(handleAtRequest, undefined, staleResponse, 100, snippet);

    expect(applied).toBe(false);
    expect(snippet.loadData).not.toHaveBeenCalled();
  });
});
