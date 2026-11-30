import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { platformApi } from './platformApi.js'

function sources(folder) {
  return readdirSync(folder, { withFileTypes: true }).flatMap((entry) => {
    const path = join(folder, entry.name)
    if (entry.isDirectory()) return sources(path)
    return /\.jsx?$/.test(entry.name) && !/\.test\.js$/.test(entry.name) ? [path] : []
  })
}

test('every platformApi method the pages call is defined', () => {
  // A page that calls a removed method fails only when its button is clicked:
  // ChainView kept calling chatStreamRaw for ten weeks after it was deleted.
  const missing = []
  for (const path of sources(fileURLToPath(new URL('.', import.meta.url)))) {
    for (const [, name] of readFileSync(path, 'utf8').matchAll(/platformApi\.(\w+)/g)) {
      if (typeof platformApi[name] !== 'function') missing.push(`${path}: ${name}`)
    }
  }
  assert.deepEqual(missing, [])
})
