import assert from 'node:assert/strict';
import { test } from 'node:test';
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { mediaPayloadForLocalFile, mediaPayloadForVideoFile, verifySealedDocument } from './bridge_helpers.js';

test('sealed documents stream by canonical URL and reject changed bytes or writable files', () => {
  const directory = mkdtempSync(path.join(tmpdir(), 'egress-requester-'));
  try {
    chmodSync(directory, 0o700);
    const file = path.join(directory, 'report.pdf');
    const bytes = Buffer.from('private fixture');
    writeFileSync(file, bytes, { mode: 0o400 });
    const seal = { fileName: 'report.pdf', mimeType: 'application/pdf', size: bytes.length,
      sha256: createHash('sha256').update(bytes).digest('hex') };
    verifySealedDocument(file, seal);
    const payload = mediaPayloadForLocalFile({ filePath: file, mediaType: 'document', sealedDocument: seal },
      () => { throw new Error('document must not buffer'); });
    assert.deepEqual(payload.document, { url: file });
    assert.throws(() => verifySealedDocument(file, { ...seal, sha256: '0'.repeat(64) }), /digest differs/);
    chmodSync(file, 0o600);
    assert.throws(() => verifySealedDocument(file, seal), /not private/);
    assert.throws(() => mediaPayloadForLocalFile({ filePath: file, mediaType: 'document',
      fileName: '../report.pdf', sealedDocument: seal }), /binding is invalid/);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});

test('native video dimensions are explicit and unavailable dimensions fail closed', () => {
  const options = { buffer: Buffer.from('fixture'), filePath: '/tmp/clip.mp4' };
  const payload = mediaPayloadForVideoFile(options, () => ({ width: 1920, height: 1080 }));
  assert.equal(payload.width, 1920);
  assert.equal(payload.height, 1080);
  assert.throws(() => mediaPayloadForVideoFile(options, () => ({ width: 0, height: 1080 })), /dimensions invalid/);
});
