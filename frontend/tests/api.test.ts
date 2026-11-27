import assert from 'node:assert/strict'
import test from 'node:test'
import { api, ApiError } from '../src/api.ts'

test('run lookup exposes the HTTP status and preserves the API error detail', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: '动态运行不存在' }, { status: 404 }))

  await assert.rejects(api('/autonomous/runs/missing'), (error: unknown) =>
    error instanceof ApiError && error.status === 404 && error.message === '动态运行不存在')
})

test('a non-JSON HTTP failure retains its status', async t => {
  t.mock.method(globalThis, 'fetch', async () => new Response('Not Found', { status: 404 }))

  await assert.rejects(api('/runs/missing'), (error: unknown) =>
    error instanceof ApiError && error.status === 404)
})

test('a network failure does not invent an HTTP status', async t => {
  const failure = new TypeError('Failed to fetch')
  t.mock.method(globalThis, 'fetch', async () => { throw failure })

  await assert.rejects(api('/runs/existing'), (error: unknown) => error === failure)
})

test('successful lookup still returns the record', async t => {
  const record = { id: 'existing', status: 'succeeded' }
  t.mock.method(globalThis, 'fetch', async () => Response.json(record))

  assert.deepEqual(await api('/runs/existing'), record)
})
